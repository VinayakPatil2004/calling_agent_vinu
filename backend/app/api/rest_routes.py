"""
REST API routes for status, testing STT, TTS, and text chat.
"""
import os
import hmac
import logging
from fastapi import APIRouter, UploadFile, File, Form, HTTPException, Request, Security, Depends, status
from fastapi.security import APIKeyHeader, HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
from backend.app.core.config import settings
from backend.app.integrations.sarvam.stt import stt_client
from backend.app.integrations.sarvam.tts import tts_client
from backend.app.integrations.llm.client import llm_client
from backend.app.services.citylinc_knowledge import knowledge_service
from backend.app.services.language_detector import language_detector
from backend.app.orchestrator.conversation_manager import conversation_manager
from backend.app.services.circuit_breaker import sarvam_circuit_breaker
from backend.app.services.dynamic_tts_cache import dynamic_tts_cache
from backend.app.services.hybrid_policy_engine import hybrid_policy_engine
from backend.app.services.policy_broadcast import policy_broadcast_service
from backend.app.services.session_store import SessionConflictError, SessionStoreUnavailableError

logger = logging.getLogger("citylinc.api.admin")
admin_key_header = APIKeyHeader(name="X-Admin-Key", auto_error=False)
security_bearer = HTTPBearer(auto_error=False)

def verify_policy_admin_auth(
    request: Request,
    x_admin_key: Optional[str] = Security(admin_key_header),
    bearer: Optional[HTTPAuthorizationCredentials] = Security(security_bearer)
) -> Dict[str, Any]:
    """
    Enforces constant-time administrative API key authentication for policy management.
    Requires POLICY_ADMIN_API_KEY (>= 16 characters).
    Rejects unauthorized access with HTTP 401.
    """
    configured_key = settings.POLICY_ADMIN_API_KEY or os.getenv("ADMIN_API_KEY", "")
    if not configured_key or len(configured_key) < 16:
        logger.error("[Security] Admin endpoint called but POLICY_ADMIN_API_KEY is not configured or < 16 chars.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Policy administrative access is unconfigured. Set a secure POLICY_ADMIN_API_KEY (>=16 chars)."
        )

    provided = x_admin_key or (bearer.credentials if bearer else None)
    if not provided:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing administrative authorization header (X-Admin-Key or Authorization: Bearer <key> required)."
        )

    if not hmac.compare_digest(provided.encode("utf-8"), configured_key.encode("utf-8")):
        client_ip = request.client.host if request.client else "unknown"
        logger.warning(f"[SecurityAudit] Unauthorized policy admin attempt from IP={client_ip}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid administrative API key."
        )

    client_ip = request.client.host if request.client else "unknown"
    return {"client_ip": client_ip, "authenticated": True}

router = APIRouter(prefix="/api", tags=["API"])

class StatusResponse(BaseModel):
    project: str
    version: str
    sarvam_key_configured: bool
    stt_model: str
    tts_model: str
    supported_languages: List[str]
    loaded_timetables: int
    loaded_routes: int
    loaded_pass_categories: int
    sarvam_quota_exhausted: bool = False
    circuit_breaker_state: str = "CLOSED"
    circuit_breaker_reason: str = "Normal"
    tts_cache_stats: Optional[Dict[str, Any]] = None

class ChatRequest(BaseModel):
    session_id: Optional[str] = None
    message: str
    language: Optional[str] = "mr-IN"

class TTSRequest(BaseModel):
    text: str
    language: Optional[str] = "mr-IN"
    speaker: Optional[str] = None
    pace: Optional[float] = 1.0


@router.get("/status", response_model=StatusResponse)
async def get_status():
    """Returns application status, loaded transit data, and API key availability."""
    quota_info = sarvam_circuit_breaker.get_quota_status()
    return StatusResponse(
        project=settings.PROJECT_NAME,
        version=settings.VERSION,
        sarvam_key_configured=settings.has_sarvam_key,
        stt_model=settings.SARVAM_STT_MODEL,
        tts_model=settings.SARVAM_TTS_MODEL,
        supported_languages=settings.SUPPORTED_LANGUAGES,
        loaded_timetables=len(knowledge_service.timetables),
        loaded_routes=len(knowledge_service.routes_by_id),
        loaded_pass_categories=len(knowledge_service.bus_passes),
        sarvam_quota_exhausted=quota_info["is_quota_exhausted"],
        circuit_breaker_state=quota_info["state"],
        circuit_breaker_reason=quota_info["last_error"] or "Normal",
        tts_cache_stats=dynamic_tts_cache.get_stats()
    )


@router.get("/tts-cache/stats")
async def get_tts_cache_stats():
    """Returns real-time Dynamic TTS Cache metrics and cost savings."""
    return dynamic_tts_cache.get_stats()


@router.get("/credits/status")
async def get_credits_status():
    """Returns detailed quota and credit health status for STT & TTS."""
    quota_info = sarvam_circuit_breaker.get_quota_status()
    is_exhausted = quota_info["is_quota_exhausted"]
    has_key = settings.has_sarvam_key

    if is_exhausted:
        display_status = "exhausted"
        user_message = "Sarvam क्रेडिट संपले आहे (HTTP 402). मोफत Google STT व Microsoft Edge-TTS (मराठी) स्वयंचलित सक्रिय झाले आहेत."
    elif not has_key:
        display_status = "no_key"
        user_message = "SARVAM_API_KEY कॉन्फिगर केलेली नाही. मोफत Edge-TTS (मराठी) सक्रिय आहे."
    elif quota_info["state"] == "OPEN":
        display_status = "error"
        user_message = f"Sarvam सर्व्हिस तात्पुरती डाऊन आहे ({quota_info['last_error']}). मोफत Google STT व Edge-TTS सक्रिय आहेत."
    else:
        display_status = "active"
        user_message = "Sarvam Saaras v4 STT आणि Bulbul v3 TTS क्रेडिट्स सक्रिय व सुरक्षित आहेत."

    return {
        "provider": "sarvam",
        "status": display_status,
        "quota_exhausted": is_exhausted,
        "key_configured": has_key,
        "circuit_state": quota_info["state"],
        "stt_model": settings.SARVAM_STT_MODEL if display_status == "active" else "google_free_stt",
        "tts_model": settings.SARVAM_TTS_MODEL if display_status == "active" else "edge_tts:AarohiNeural",
        "fallback_stt_provider": "google_free",
        "fallback_tts_provider": "edge_tts",
        "message": user_message
    }


@router.post("/stt/transcribe")
async def transcribe_audio(
    file: UploadFile = File(...),
    language: Optional[str] = Form("unknown")
):
    """Transcribes an uploaded audio file using Sarvam STT (Saaras v4)."""
    try:
        audio_bytes = await file.read()
        res = await stt_client.transcribe(
            audio_bytes=audio_bytes,
            language_code=language or "unknown",
            filename=file.filename or "audio.wav",
            mime_type=file.content_type or "audio/wav"
        )
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/tts/synthesize")
async def synthesize_speech(req: TTSRequest):
    """Synthesizes text into audio using Sarvam TTS (Bulbul v3)."""
    try:
        res = await tts_client.synthesize(
            text=req.text,
            language_code=req.language or "mr-IN",
            speaker=req.speaker,
            pace=req.pace or 1.0
        )
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/chat")
async def chat(req: ChatRequest):
    """Text-based chat endpoint with context tracking and multilingual persistence."""
    clean_message = (req.message or "").strip()
    if not clean_message:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Message cannot be empty.",
        )

    try:
        session = conversation_manager.get_or_create_session(req.session_id, language="mr-IN")

        # Detect language dynamically from message text and session context
        det_result = language_detector.detect(
            text=clean_message,
            context_language=session.current_language,
            user_preference=req.language if req.language in ("mr-IN", "hi-IN", "en-IN") else None
        )
        detected_lang = det_result.language

        session, turn_id = conversation_manager.mutate_and_save(
            session,
            lambda s: s.add_user_message(clean_message, language=detected_lang),
        )
        history_snapshot = [dict(msg) for msg in session.history]

        reply = await llm_client.generate_response(history_snapshot, language_code=detected_lang)
        if not reply or not str(reply).strip():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Assistant response temporarily unavailable.",
            )

        session, appended = conversation_manager.mutate_and_save(
            session,
            lambda s: s.add_assistant_message(reply, turn_id),
        )
        if not appended:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Conversation turn was interrupted or superseded before completion.",
            )

        return {
            "session_id": session.session_id,
            "turn_id": turn_id,
            "language": detected_lang,
            "confidence": det_result.confidence,
            "response": reply
        }
    except HTTPException:
        raise
    except SessionConflictError:
        logger.warning("REST /api/chat failed: session concurrency conflict after retries.")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Session state conflict; please retry.",
        )
    except SessionStoreUnavailableError:
        logger.error("REST /api/chat failed: session store unavailable.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Session temporarily unavailable.",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/policies/reload")
async def reload_policies_endpoint(
    request: Request,
    auth: Dict[str, Any] = Depends(verify_policy_admin_auth)
):
    """
    Administrative authenticated endpoint to trigger atomic policy reload.
    Propagates across all cluster workers via Redis Pub/Sub when configured.
    """
    client_ip = auth.get("client_ip", "unknown")
    worker_pid = os.getpid()
    logger.info(f"[SecurityAudit] Authenticated policy reload requested by IP={client_ip} on worker PID={worker_pid}")
    result = await policy_broadcast_service.publish_reload(requested_by="admin_api", client_ip=client_ip)
    return result


@router.get("/policies/status")
async def get_policies_status(
    auth: Dict[str, Any] = Depends(verify_policy_admin_auth)
):
    """Authenticated endpoint returning policy snapshot generation, count, and cluster metadata."""
    snap = hybrid_policy_engine.current_snapshot
    health = policy_broadcast_service.get_health_status()
    return {
        "generation_id": snap.generation_id,
        "policy_count": len(snap.policies),
        "loaded_at": snap.loaded_at.isoformat(),
        "is_immutable": True,
        "worker_id": health["worker_id"],
        "worker_pid": os.getpid(),
        "broadcast_mode": "redis_cluster" if policy_broadcast_service.is_configured else "standalone_worker",
        "broadcast_health": health
    }

