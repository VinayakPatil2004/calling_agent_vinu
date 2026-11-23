"""
REST API routes for status, testing STT, TTS, and text chat.
"""
from fastapi import APIRouter, UploadFile, File, Form, HTTPException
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

    if not has_key:
        display_status = "no_key"
        user_message = "SARVAM_API_KEY कॉन्फिगर केलेली नाही. मोफत Edge-TTS (मराठी) सक्रिय आहे."
    elif is_exhausted:
        display_status = "exhausted"
        user_message = "Sarvam क्रेडिट संपले आहे (HTTP 402). मोफत Google STT व Microsoft Edge-TTS (मराठी) स्वयंचलित सक्रिय झाले आहेत."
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
    """Text-based chat endpoint with context tracking and multilingual response."""
    try:
        session = conversation_manager.get_or_create_session(req.session_id, language="mr-IN")
        
        # Detect language dynamically from message text and session context
        det_result = language_detector.detect(
            text=req.message,
            context_language=session.current_language,
            user_preference=req.language if req.language in ("mr-IN", "hi-IN", "en-IN") else None
        )
        detected_lang = det_result.language

        turn_id = session.add_user_message(req.message, language=detected_lang)
        reply = await llm_client.generate_response(session.history, language_code=detected_lang)
        session.add_assistant_message(reply, turn_id)
        
        return {
            "session_id": session.session_id,
            "turn_id": turn_id,
            "language": detected_lang,
            "confidence": det_result.confidence,
            "response": reply
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

