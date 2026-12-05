"""
Sarvam Text-to-Speech (TTS) Client.
Supports Bulbul v3 model for Marathi (mr-IN), Hindi (hi-IN), and English (en-IN).
Phase 3: Hardened with Circuit Breaker and Zero-Latency Pre-Rendered Audio Fallback.
"""
import base64
import io
import math
import struct
import wave
import logging
from typing import Dict, Any, Optional
import httpx

from backend.app.core.config import settings
from backend.app.core.exceptions import SarvamAPIError
from backend.app.services.circuit_breaker import sarvam_circuit_breaker
from backend.app.services.audio_cache import audio_cache, SYSTEM_CHIME_FALLBACK
from backend.app.services.dynamic_tts_cache import dynamic_tts_cache

logger = logging.getLogger("citylinc.sarvam.tts")


def generate_chime_wav(duration_sec: float = 0.5, freq: float = 440.0) -> bytes:
    """Generates a soft, pleasant chime tone as fallback playable audio."""
    sample_rate = 16000
    n_samples = int(sample_rate * duration_sec)
    buffer = io.BytesIO()

    with wave.open(buffer, 'wb') as wav_file:
        wav_file.setnchannels(1)  # Mono
        wav_file.setsampwidth(2)  # 16-bit
        wav_file.setframerate(sample_rate)

        frames = bytearray()
        for i in range(n_samples):
            # Apply slight envelope decay
            decay = max(0.0, 1.0 - (i / n_samples))
            val = int(decay * 16000 * math.sin(2 * math.pi * freq * (i / sample_rate)))
            frames.extend(struct.pack('<h', val))

        wav_file.writeframes(frames)

    return buffer.getvalue()


class SarvamTTSClient:
    """Client for Sarvam Text-to-Speech API (Bulbul v3) with Circuit Breaker and Local Cache."""

    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None):
        self.api_key = api_key if api_key is not None else settings.SARVAM_API_KEY
        self.base_url = (base_url or settings.SARVAM_BASE_URL).rstrip("/")
        self.endpoint = f"{self.base_url}/text-to-speech"
        self.model = settings.SARVAM_TTS_MODEL

    async def _try_edge_tts_fallback(
        self,
        text: str,
        language_code: str = "mr-IN",
        speaker: str = "shubh",
        pace: float = 1.0,
        model: str = "bulbul:v3",
        codec: str = "mp3",
        include_raw_bytes: bool = False
    ) -> Optional[Dict[str, Any]]:
        """Attempts synthesis via free Microsoft Edge-TTS before static chime fallback."""
        try:
            from backend.app.services.edge_tts_service import edge_tts_service
            from backend.app.services.audio_codec import audio_bytes_to_wav
            audio_bytes = await edge_tts_service.synthesize(text=text, language_code=language_code)
            if audio_bytes and len(audio_bytes) > 200:
                if (codec or "").lower() == "wav":
                    audio_bytes = audio_bytes_to_wav(audio_bytes, target_rate=16000)
                b64_audio = base64.b64encode(audio_bytes).decode("ascii")
                # Persist to dynamic cache so future identical queries are 0ms
                dynamic_tts_cache.put(
                    text=text,
                    language_code=language_code,
                    speaker=speaker,
                    pace=pace,
                    model=model,
                    codec=codec,
                    audio_base64=b64_audio,
                    audio_bytes=audio_bytes
                )
                res = {
                    "audio_base64": b64_audio,
                    "format": f"audio/{codec}",
                    "language_code": language_code,
                    "provider": "edge_tts",
                    "is_fallback": True,
                    "cached": False
                }
                if include_raw_bytes:
                    res["audio_bytes"] = audio_bytes
                return res
        except Exception as e:
            logger.warning(f"Edge-TTS fallback attempted but failed: {e}")
        return None

    async def synthesize(
        self,
        text: str,
        language_code: str = "mr-IN",
        speaker: Optional[str] = None,
        pace: float = 1.0,
        model: Optional[str] = None,
        output_audio_codec: str = "mp3",
        raise_on_error: bool = False,
        include_raw_bytes: bool = False
    ) -> Dict[str, Any]:
        """
        Synthesizes speech from text using Sarvam Bulbul v3 with Dynamic Persistent Caching.
        If Sarvam is down, quota exhausted (402), or circuit is OPEN,
        gracefully returns pre-rendered audio from audio_cache without crashing.
        """
        clean_text = text.strip()
        if not clean_text:
            return {"audio_base64": "", "format": f"audio/{output_audio_codec}", "error": "Empty text"}

        # Limit text length to Bulbul constraint
        if len(clean_text) > 2500:
            clean_text = clean_text[:2500]

        # Safeguard: Verify text language alignment
        from backend.app.services.language_detector import language_detector
        text_lang_check = language_detector.detect(clean_text, context_language=language_code)
        if text_lang_check.confidence >= 0.85 and text_lang_check.language != language_code:
            logger.warning(
                f"TTS language mismatch aligned: requested '{language_code}' but text is "
                f"'{text_lang_check.language}' ({text_lang_check.reason}). Using '{text_lang_check.language}' for synthesis."
            )
            language_code = text_lang_check.language

        target_model = model or self.model
        target_speaker = speaker or settings.SPEAKER_MAP.get(language_code, settings.SARVAM_TTS_SPEAKER)

        # 0. Check Dynamic Persistent TTS Cache (0ms latency, 0 credit usage)
        cached_result = dynamic_tts_cache.get(
            text=clean_text,
            language_code=language_code,
            speaker=target_speaker,
            pace=pace,
            model=target_model,
            codec=output_audio_codec,
            include_raw_bytes=include_raw_bytes
        )
        if cached_result:
            return cached_result

        # 1. Fallback if API key is not configured (Edge-TTS first, then static chimes)
        if not self.api_key or len(self.api_key) < 5:
            logger.warning("SARVAM_API_KEY is not configured in backend/.env. Attempting Edge-TTS fallback.")
            edge_res = await self._try_edge_tts_fallback(
                clean_text, language_code, target_speaker, pace, target_model, output_audio_codec, include_raw_bytes
            )
            if edge_res:
                return edge_res

            matched_key = audio_cache.match_text_to_key(clean_text)
            wav_bytes, b64_audio = audio_cache.get_wav_audio(matched_key)
            sim_res = {
                "audio_base64": b64_audio,
                "format": "audio/wav",
                "language_code": language_code,
                "is_simulation": True,
                "matched_cache_key": matched_key
            }
            if include_raw_bytes:
                sim_res["audio_bytes"] = wav_bytes
            return sim_res

        # 2. Check Circuit Breaker (Quota Exhausted 402 or Outage -> Edge-TTS first, then static chimes)
        if not sarvam_circuit_breaker.can_execute():
            logger.warning(f"Sarvam Circuit Breaker is OPEN. Attempting free Edge-TTS fallback for '{clean_text[:30]}...'")
            edge_res = await self._try_edge_tts_fallback(
                clean_text, language_code, target_speaker, pace, target_model, output_audio_codec, include_raw_bytes
            )
            if edge_res:
                edge_res["circuit_open"] = True
                return edge_res

            matched_key = audio_cache.match_text_to_key(clean_text)
            wav_bytes, b64_audio = audio_cache.get_wav_audio(matched_key)
            circuit_res = {
                "audio_base64": b64_audio,
                "format": "audio/wav",
                "language_code": language_code,
                "is_fallback": True,
                "circuit_open": True,
                "matched_cache_key": matched_key
            }
            if include_raw_bytes:
                circuit_res["audio_bytes"] = wav_bytes
            return circuit_res

        headers = {
            "api-subscription-key": self.api_key,
            "Content-Type": "application/json"
        }

        payload = {
            "text": clean_text,
            "model": target_model,
            "language_code": language_code,
            "speaker": target_speaker,
            "pace": pace,
            "speech_sample_rate": 16000 if output_audio_codec == "wav" else 24000,
            "output_audio_codec": output_audio_codec
        }

        try:
            # 3. HTTP Call with strict 5.0s timeout budget
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.post(
                    self.endpoint,
                    headers=headers,
                    json=payload
                )

                if response.status_code == 200:
                    res_json = response.json()
                    audios = res_json.get("audios", [])
                    if audios and audios[0]:
                        sarvam_circuit_breaker.record_success()
                        b64_str = audios[0]
                        raw_bytes = None
                        try:
                            raw_bytes = base64.b64decode(b64_str)
                        except Exception:
                            pass

                        # Store in dynamic cache for future instant zero-credit retrieval
                        dynamic_tts_cache.put(
                            text=clean_text,
                            language_code=language_code,
                            speaker=target_speaker,
                            pace=pace,
                            model=target_model,
                            codec=output_audio_codec,
                            audio_base64=b64_str,
                            audio_bytes=raw_bytes
                        )

                        api_res = {
                            "audio_base64": b64_str,
                            "format": f"audio/{output_audio_codec}",
                            "language_code": language_code,
                            "request_id": res_json.get("request_id"),
                            "cached": False
                        }
                        if include_raw_bytes:
                            api_res["audio_bytes"] = raw_bytes
                        return api_res

                # Non-200 Response (e.g. 402 Quota Exhausted, 5xx)
                err_msg = f"Sarvam TTS returned status {response.status_code}: {response.text[:120]}"
                logger.error(err_msg)
                sarvam_circuit_breaker.record_failure(status_code=response.status_code, error_message=err_msg)

                if raise_on_error:
                    raise SarvamAPIError(err_msg, details={"status": response.status_code, "response": response.text})

                # Safe Failover: Try Free Microsoft Edge-TTS Neural Voice
                edge_res = await self._try_edge_tts_fallback(
                    clean_text, language_code, target_speaker, pace, target_model, output_audio_codec, include_raw_bytes
                )
                if edge_res:
                    edge_res["status_code"] = response.status_code
                    return edge_res

                # Emergency Fallback to static chimes
                matched_key = audio_cache.match_text_to_key(clean_text)
                wav_bytes, b64_audio = audio_cache.get_wav_audio(matched_key)
                fallback_res = {
                    "audio_base64": b64_audio,
                    "format": "audio/wav",
                    "language_code": language_code,
                    "is_fallback": True,
                    "status_code": response.status_code,
                    "matched_cache_key": matched_key
                }
                if include_raw_bytes:
                    fallback_res["audio_bytes"] = wav_bytes
                return fallback_res

        except Exception as e:
            logger.error(f"Network error or timeout calling Sarvam TTS: {e}")
            sarvam_circuit_breaker.record_failure(status_code=504, error_message=str(e))

            if raise_on_error:
                raise SarvamAPIError(f"Network connection error to Sarvam TTS: {e}")

            # Safe Failover: Try Free Microsoft Edge-TTS Neural Voice
            edge_res = await self._try_edge_tts_fallback(
                clean_text, language_code, target_speaker, pace, target_model, output_audio_codec, include_raw_bytes
            )
            if edge_res:
                edge_res["error"] = str(e)
                return edge_res

            # Emergency Fallback to static chimes
            matched_key = audio_cache.match_text_to_key(clean_text)
            wav_bytes, b64_audio = audio_cache.get_wav_audio(matched_key)
            err_res = {
                "audio_base64": b64_audio,
                "format": "audio/wav",
                "language_code": language_code,
                "is_fallback": True,
                "error": str(e),
                "matched_cache_key": matched_key
            }
            if include_raw_bytes:
                err_res["audio_bytes"] = wav_bytes
            return err_res


# Global singleton
tts_client = SarvamTTSClient()
