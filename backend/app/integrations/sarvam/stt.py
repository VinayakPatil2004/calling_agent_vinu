"""
Sarvam Speech-to-Text (STT) Client.
Supports Saaras v4 model with multilingual auto-detection (mr-IN, hi-IN, en-IN).
"""
import io
import logging
import re
from typing import Dict, Any, Optional
import httpx
from backend.app.core.config import settings
from backend.app.core.exceptions import SarvamAPIError
from backend.app.services.audio_codec import analyze_pcm16_segment, wav_to_pcm
from backend.app.services.circuit_breaker import sarvam_circuit_breaker

logger = logging.getLogger("citylinc.sarvam.stt")

class SarvamSTTClient:
    """Client for Sarvam Speech-to-Text API (Saaras v4 / v1) with Free Google STT Fallback."""

    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None):
        self.api_key = settings.SARVAM_API_KEY if api_key is None else api_key
        self.base_url = (base_url or settings.SARVAM_BASE_URL).rstrip("/")
        self.endpoint = f"{self.base_url}/speech-to-text"
        self.model = settings.SARVAM_STT_MODEL

    async def _try_free_stt_fallback(
        self,
        audio_bytes: bytes,
        language_code: str = "mr-IN"
    ) -> Optional[Dict[str, Any]]:
        """Attempts transcription via free Google Speech Recognition before returning empty."""
        try:
            from backend.app.services.free_stt_service import free_stt_service
            res = await free_stt_service.transcribe(audio_bytes=audio_bytes, language_code=language_code)
            if res and res.get("transcript"):
                logger.info(f"Free Google STT fallback succeeded: '{res['transcript']}' ({res['language_code']})")
                return res
        except Exception as e:
            logger.warning(f"Free STT fallback attempt failed: {e}")
        return None

    async def transcribe(
        self,
        audio_bytes: bytes,
        language_code: str = "unknown",
        model: Optional[str] = None,
        filename: str = "audio.wav",
        mime_type: str = "audio/wav"
    ) -> Dict[str, Any]:
        """
        Sends audio bytes to Sarvam Speech-to-Text.
        Returns dictionary with 'transcript' and 'language_code'.
        """
        if not audio_bytes or len(audio_bytes) < 150:
            logger.warning(f"Audio payload too short ({len(audio_bytes) if audio_bytes else 0} bytes). Returning localized retry prompt.")
            return {
                "transcript": "",
                "language_code": language_code,
                "error": "audio_too_short",
                "user_message_mr": "तुमचा आवाज स्पष्ट ऐकू आला नाही. कृपया पुन्हा बोला.",
                "user_message_hi": "आपकी आवाज़ साफ़ सुनाई नहीं दी। कृपया दोबारा बोलें।",
                "user_message_en": "I couldn't hear you clearly. Please try again."
            }

        # Guard against dead silence / static WAV containers reaching Sarvam and hallucinating short tokens
        if len(audio_bytes) >= 44 and audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
            try:
                pcm_raw, srate = wav_to_pcm(audio_bytes)
                wav_metrics = analyze_pcm16_segment(pcm_raw, sample_rate=srate or 16000, min_voiced_ms=100.0, voice_rms_threshold=350.0)
                if not wav_metrics["is_probable_speech"]:
                    logger.info(
                        "[STT Gate] Rejected WAV pre-flight (%s): dur=%.1fms voiced=%.1fms ac_rms=%.1f zcr=%.4f bytes=%d",
                        wav_metrics["reason"],
                        wav_metrics["duration_ms"],
                        wav_metrics["voiced_ms"],
                        wav_metrics["ac_rms"],
                        wav_metrics["zcr"],
                        len(audio_bytes),
                    )
                    return {
                        "transcript": "",
                        "language_code": language_code,
                        "error": wav_metrics["reason"],
                        "audio_metrics": wav_metrics,
                    }
            except Exception as wav_err:
                logger.warning(f"[STT Gate] Unreadable WAV payload ({len(audio_bytes)} bytes): {wav_err}")
                return {
                    "transcript": "",
                    "language_code": language_code,
                    "error": "unreadable_audio",
                }

        target_model = model or self.model

        # If no API key configured, provide structured simulation / test response
        if not self.api_key or len(self.api_key) < 5:
            logger.warning("SARVAM_API_KEY is not configured in backend/.env. Returning simulation/test response.")
            return {
                "transcript": "नमस्कार, सिटीलिंक नाशिक बस सेवेबद्दल माहिती हवी आहे",
                "language_code": "mr-IN",
                "is_simulation": True,
                "note": "Configure SARVAM_API_KEY in backend/.env for live cloud transcription."
            }

        # Check Circuit Breaker (Quota Exhausted 402 or Outage -> Try Free Google STT Fallback)
        if not sarvam_circuit_breaker.can_execute():
            logger.warning("Sarvam Circuit Breaker is OPEN. Attempting Free Google STT fallback.")
            free_res = await self._try_free_stt_fallback(audio_bytes, language_code)
            if free_res and free_res.get("transcript"):
                return free_res
            return {
                "transcript": "",
                "language_code": language_code,
                "error": "circuit_open",
                "user_message_mr": "तुमचा आवाज स्पष्ट ऐकू आला नाही. कृपया पुन्हा बोला.",
                "user_message_hi": "आपकी आवाज़ साफ़ सुनाई नहीं दी। कृपया दोबारा बोलें।",
                "user_message_en": "I couldn't hear you clearly. Please try again."
            }

        headers = {
            "api-subscription-key": self.api_key
        }

        # 1. Container Signature Inspection for foolproof audio container detection
        detected_mime = None
        detected_filename = None
        if len(audio_bytes) >= 4:
            if audio_bytes[:4] == b"\x1a\x45\xdf\xa3":
                detected_mime = "audio/webm"
                detected_filename = "recording.webm"
            elif audio_bytes[:4] == b"RIFF" and len(audio_bytes) >= 12 and audio_bytes[8:12] == b"WAVE":
                detected_mime = "audio/wav"
                detected_filename = "recording.wav"
            elif audio_bytes[:4] == b"OggS":
                detected_mime = "audio/ogg"
                detected_filename = "recording.ogg"
            elif audio_bytes[:3] == b"ID3" or (len(audio_bytes) >= 2 and audio_bytes[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
                detected_mime = "audio/mpeg"
                detected_filename = "recording.mp3"
            elif len(audio_bytes) >= 8 and audio_bytes[4:8] == b"ftyp":
                detected_mime = "audio/mp4"
                detected_filename = "recording.mp4"

        # 2. Normalize multipart upload Content-Type and filename
        clean_mime = (mime_type or "").split(";")[0].strip().lower()
        if detected_mime:
            actual_filename = detected_filename
            clean_mime = detected_mime
        elif "webm" in clean_mime or "opus" in clean_mime:
            actual_filename = "recording.webm"
            clean_mime = "audio/webm"
        elif "mp4" in clean_mime or "m4a" in clean_mime or "aac" in clean_mime:
            actual_filename = "recording.mp4"
            clean_mime = "audio/mp4"
        elif "mp3" in clean_mime or "mpeg" in clean_mime:
            actual_filename = "recording.mp3"
            clean_mime = "audio/mpeg"
        elif "ogg" in clean_mime:
            actual_filename = "recording.ogg"
            clean_mime = "audio/ogg"
        elif "wav" in clean_mime:
            actual_filename = "recording.wav"
            clean_mime = "audio/wav"
        else:
            actual_filename = "recording.webm" if "webm" in filename else "recording.wav"
            clean_mime = "audio/webm" if "webm" in filename else "audio/wav"

        # Diagnostic log showing filename, MIME type and byte size before the Sarvam request
        logger.info(
            f"Preparing Sarvam STT request: filename='{actual_filename}', "
            f"content_type='{clean_mime}', byte_size={len(audio_bytes)} bytes, model='{target_model}'"
        )

        files = {
            "file": (actual_filename, audio_bytes, clean_mime)
        }
        data = {
            "model": target_model,
            "mode": "transcribe",
            "prompt": "CityLinc Nashik, सीबीएस, केबीटी सर्कल, निमाणी, शालिमार, सातपूर, त्र्यंबकेश्वर, गंगापूर, द्वारका, बस पास"
        }
        
        # If user explicitly selected a language or "unknown" for auto-detection
        if language_code and language_code != "auto":
            data["language_code"] = language_code
        else:
            data["language_code"] = "unknown"

        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                response = await client.post(
                    self.endpoint,
                    headers=headers,
                    files=files,
                    data=data
                )
                
                # Gracefully handle Sarvam 400 Bad Request ("Failed to read the file, please check the audio format.")
                if response.status_code == 400:
                    err_text = response.text
                    logger.warning(f"Sarvam STT returned 400 Bad Request for {actual_filename} ({len(audio_bytes)} bytes): {err_text}")
                    return {
                        "transcript": "",
                        "language_code": language_code,
                        "error": "unreadable_audio",
                        "sarvam_error": err_text,
                        "user_message_mr": "तुमचा आवाज स्पष्ट ऐकू आला नाही. कृपया पुन्हा बोला.",
                        "user_message_hi": "आपकी आवाज़ साफ़ सुनाई नहीं दी। कृपया दोबारा बोलें।",
                        "user_message_en": "I couldn't hear you clearly. Please try again."
                    }

                if response.status_code != 200:
                    err_msg = f"Sarvam STT failed with status {response.status_code}: {response.text}"
                    logger.error(err_msg)
                    sarvam_circuit_breaker.record_failure(status_code=response.status_code, error_message=err_msg)

                    # Failover to Free Google STT
                    free_res = await self._try_free_stt_fallback(audio_bytes, language_code)
                    if free_res and free_res.get("transcript"):
                        return free_res

                    return {
                        "transcript": "",
                        "language_code": language_code,
                        "error": "api_error",
                        "status_code": response.status_code,
                        "sarvam_error": response.text,
                        "user_message_mr": "तुमचा आवाज स्पष्ट ऐकू आला नाही. कृपया पुन्हा बोला."
                    }

                res_json = response.json()
                transcript = res_json.get("transcript", "").strip()
                detected_lang = res_json.get("language_code", language_code)
                confidence_val = res_json.get("language_probability") or res_json.get("confidence")
                try:
                    stt_confidence = float(confidence_val) if confidence_val is not None else None
                except (TypeError, ValueError):
                    stt_confidence = None

                # Filter pure punctuation / meaningless artifacts
                if transcript and not re.sub(r"[\s\u0964\u0965.,!?;:\"'“”‘’()\-]+", "", transcript):
                    logger.info("[STT Gate] Dropped punctuation-only transcript.")
                    transcript = ""

                sarvam_circuit_breaker.record_success()

                transcript_len = len(transcript)
                word_count = len(transcript.split())
                logger.info(
                    "STT Transcript: Length: %d chars, Words: %d [Lang: %s, Conf: %s]",
                    transcript_len,
                    word_count,
                    detected_lang,
                    f"{stt_confidence:.2f}" if stt_confidence is not None else "n/a",
                )
                return {
                    "transcript": transcript,
                    "language_code": detected_lang,
                    "confidence": stt_confidence,
                    "raw": res_json
                }

        except httpx.TimeoutException as e:
            logger.error(f"Timeout calling Sarvam STT: {e}")
            sarvam_circuit_breaker.record_failure(status_code=504, error_message=str(e))
            free_res = await self._try_free_stt_fallback(audio_bytes, language_code)
            if free_res and free_res.get("transcript"):
                return free_res
            return {
                "transcript": "",
                "language_code": language_code,
                "error": "timeout",
                "details": str(e),
                "user_message_mr": "तुमचा आवाज स्पष्ट ऐकू आला नाही. कृपया पुन्हा बोला."
            }
        except httpx.RequestError as e:
            logger.error(f"Network error calling Sarvam STT: {e}")
            sarvam_circuit_breaker.record_failure(status_code=502, error_message=str(e))
            free_res = await self._try_free_stt_fallback(audio_bytes, language_code)
            if free_res and free_res.get("transcript"):
                return free_res
            return {
                "transcript": "",
                "language_code": language_code,
                "error": "api_error",
                "details": str(e),
                "user_message_mr": "तुमचा आवाज स्पष्ट ऐकू आला नाही. कृपया पुन्हा बोला."
            }

# Global singleton
stt_client = SarvamSTTClient()

