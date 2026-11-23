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
from typing import Dict, Optional, Tuple
from fastapi import APIRouter, Request, HTTPException, status
from pydantic import BaseModel
from aiortc import RTCPeerConnection, RTCSessionDescription, RTCConfiguration, RTCIceServer, MediaStreamTrack
from aiortc.contrib.media import MediaRelay

from backend.app.core.config import settings
from backend.app.integrations.sarvam.stt import stt_client
from backend.app.integrations.sarvam.tts import tts_client
from backend.app.integrations.llm.client import llm_client
from backend.app.services.webrtc_media import CityLincAudioTrack, InboundAudioReceiver
from backend.app.services.conversation_context import context_engine
from backend.app.services.transit_tools import clean_text_for_voice
from backend.app.services.session_store import UnifiedSession, session_store
from backend.app.services.call_restriction_service import WEB_DAILY_LIMIT_EXCEEDED_MESSAGE_MR
from backend.app.services.live_debug_recorder import live_inspector
from backend.app.database.call_storage import call_storage

logger = logging.getLogger("citylinc.webrtc.router")

router = APIRouter(prefix="/api/webrtc", tags=["WebRTC"])

# Active WebRTC PeerConnections registry: session_id -> metadata
_active_peer_connections: Dict[str, Dict] = {}

# Simple in-memory IP daily session counter to enforce Phase 4 rate limits
_daily_ip_sessions: Dict[str, list] = {}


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
    client_ip = request.client.host if request.client else "127.0.0.1"

    # 1. Enforce Web Rate Limiting
    if not _check_ip_rate_limit(client_ip):
        logger.warning(f"WebRTC offer rejected: IP {client_ip} exceeded daily session limit.")
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=WEB_DAILY_LIMIT_EXCEEDED_MESSAGE_MR
        )

    session_id = offer_req.session_id or str(uuid.uuid4())
    req_language = offer_req.language if offer_req.language in settings.SUPPORTED_LANGUAGES else "mr-IN"

    # 2. Initialize or fetch UnifiedSession
    session = session_store.get(session_id)
    if not session:
        session = UnifiedSession(
            session_id=session_id,
            default_language=req_language,
            client_ip=client_ip
        )
        session_store.save(session)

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

    connection_meta = {
        "pc": pc,
        "outbound_track": outbound_audio_track,
        "inbound_receiver": None,
        "data_channel": None,
        "session": session,
        "start_time": time.time(),
        "turn_count": 0,
        "client_ip": client_ip
    }
    _active_peer_connections[session_id] = connection_meta

    # 5. DataChannel for Map, Transcript and Status
    def _send_dc_message(data: dict):
        dc = connection_meta.get("data_channel")
        if dc and dc.readyState == "open":
            try:
                dc.send(json.dumps(data))
            except Exception as e:
                logger.debug(f"DataChannel send failed: {e}")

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
                    outbound_audio_track.flush()
                    session.interrupt()
                    _send_dc_message({"type": "interrupted", "status": "listening"})
                elif mtype == "reset":
                    session.history.clear()
                    context_engine.clear_context(session.session_id)
                    _send_dc_message({"type": "status", "status": "idle", "message": "Conversation reset."})
                elif mtype == "ping":
                    _send_dc_message({"type": "pong"})
                elif mtype == "text":
                    query_text = (data.get("text") or "").strip()
                    if query_text:
                        asyncio.create_task(_process_query_and_reply(query_text))
            except Exception as ex:
                logger.debug(f"DataChannel message parse error: {ex}")

    # Helper function for unified processing of voice transcripts and text queries
    async def _process_query_and_reply(
        query_text: str,
        user_audio_bytes: Optional[bytes] = None,
        stt_latency_ms: float = 0.0
    ):
        if not query_text:
            _send_dc_message({"type": "status", "status": "listening"})
            return

        connection_meta["turn_count"] += 1
        curr_turn = session.add_user_message(query_text)

        _send_dc_message({
            "type": "transcript",
            "role": "user",
            "text": query_text
        })

        # Step B: Tier 1 Deterministic Context Engine
        _send_dc_message({
            "type": "status",
            "status": "thinking",
            "stage": "nlu"
        })
        nlu_start = time.perf_counter()
        ctx_response = context_engine.process_turn(session.session_id, query_text)
        response_text = ctx_response.get("text", "")
        map_action = ctx_response.get("map_action")
        handled_deterministically = ctx_response.get("handled_deterministically", True)

        # Step C: Tier 2 Hybrid LLM with Transit Tools if required
        if not handled_deterministically:
            _send_dc_message({
                "type": "status",
                "status": "thinking",
                "stage": "llm"
            })
            try:
                llm_out = await llm_client.generate_response(
                    messages=session.history,
                    language=session.current_language
                )
                if llm_out and llm_out.strip():
                    response_text = clean_text_for_voice(llm_out)
            except Exception as e:
                logger.error(f"WebRTC LLM tool calling failed: {e}")

        if not response_text:
            response_text = "मला समजले नाही. कृपया पुन्हा सांगा."

        nlu_latency_ms = (time.perf_counter() - nlu_start) * 1000

        session.add_assistant_message(response_text, curr_turn)
        _send_dc_message({
            "type": "transcript",
            "role": "assistant",
            "text": response_text
        })

        if map_action:
            _send_dc_message({
                "type": "map_action",
                "action": map_action.get("action"),
                "data": map_action.get("data")
            })

        # Step D: Synthesize & Stream Speech
        _send_dc_message({
            "type": "status",
            "status": "speaking"
        })

        tts_start = time.perf_counter()
        audio_bytes = None
        try:
            tts_res = await tts_client.synthesize(
                text=response_text,
                language_code=session.current_language,
                include_raw_bytes=True
            )
            audio_bytes = tts_res.get("audio_bytes")
            if not audio_bytes and tts_res.get("audio_base64"):
                try:
                    audio_bytes = base64.b64decode(tts_res["audio_base64"])
                except Exception:
                    pass

            is_tts_cached = tts_res.get("cached", False)
            if is_tts_cached:
                logger.info(f"⚡ [WebRTC] Dynamic TTS cache hit for turn {curr_turn} (0ms, 0 credits used).")
                _send_dc_message({
                    "type": "tts_cache_hit",
                    "saved_characters": len(response_text)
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
            session_id=session.session_id,
            turn_id=curr_turn,
            channel="webrtc",
            user_audio_bytes=user_audio_bytes,
            user_transcript=query_text,
            assistant_response_text=response_text,
            assistant_audio_bytes=audio_bytes,
            stt_latency_ms=stt_latency_ms,
            nlu_latency_ms=nlu_latency_ms,
            tts_latency_ms=tts_latency_ms,
            total_latency_ms=total_latency_ms,
            handled_deterministically=handled_deterministically
        )

        _send_dc_message({
            "type": "status",
            "status": "listening"
        })

    # 6. Inbound Media Track Consumption & AI Intelligence Pipeline
    @pc.on("track")
    def on_track(track: MediaStreamTrack):
        logger.info(f"WebRTC inbound track received: {track.kind} for session {session_id}")
        if track.kind == "audio":
            async def on_speech_started():
                """Instant Barge-In: Flushes outbound queue and drops pending TTS."""
                outbound_audio_track.flush()
                session.interrupt()
                _send_dc_message({
                    "type": "interrupted",
                    "status": "listening"
                })

            async def on_utterance_complete(wav_bytes: bytes):
                """Processes complete speech utterance through CityLinc 3-Tier AI."""
                if not wav_bytes or len(wav_bytes) < 640:
                    return

                _send_dc_message({
                    "type": "status",
                    "status": "thinking",
                    "stage": "stt"
                })

                # Sarvam STT Transcription
                stt_start = time.perf_counter()
                try:
                    stt_res = await stt_client.transcribe(
                        audio_bytes=wav_bytes,
                        language_code=session.current_language,
                        mime_type="audio/wav"
                    )
                    transcript = (stt_res.get("transcript") or "").strip()
                except Exception as ex:
                    logger.error(f"WebRTC STT Error: {ex}")
                    transcript = ""

                stt_latency_ms = (time.perf_counter() - stt_start) * 1000

                if not transcript:
                    _send_dc_message({"type": "status", "status": "listening"})
                    return

                await _process_query_and_reply(
                    query_text=transcript,
                    user_audio_bytes=wav_bytes,
                    stt_latency_ms=stt_latency_ms
                )

            receiver = InboundAudioReceiver(
                track=track,
                on_speech_started=on_speech_started,
                on_utterance_complete=on_utterance_complete,
                speech_energy_threshold=480.0,
                silence_duration_ms=400,
                min_speech_duration_ms=260
            )
            connection_meta["inbound_receiver"] = receiver
            receiver.start()

    # 7. Connection State & Cleanup Handler
    @pc.on("connectionstatechange")
    async def on_connectionstatechange():
        logger.info(f"WebRTC connection state for {session_id}: {pc.connectionState}")
        if pc.connectionState in ("failed", "closed"):
            await _cleanup_webrtc_session(session_id)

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


async def _cleanup_webrtc_session(session_id: str):
    """Safely closes PeerConnection, cleans media tracks, and logs call metrics."""
    meta = _active_peer_connections.pop(session_id, None)
    if not meta:
        return

    logger.info(f"Cleaning up WebRTC session {session_id}")
    try:
        if meta.get("inbound_receiver"):
            await meta["inbound_receiver"].stop()
        if meta.get("outbound_track"):
            meta["outbound_track"].close()
        if meta.get("pc"):
            await meta["pc"].close()
    except Exception as e:
        logger.debug(f"Error during WebRTC peer connection close: {e}")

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
        "status": "ready",
        "active_webrtc_sessions": len(_active_peer_connections),
        "protocol": "WHEP (Gathered SDP)",
        "hardware_aec": True,
        "codec": "Opus 48kHz"
    }
