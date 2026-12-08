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
from backend.app.services.circuit_breaker import (
    CircuitState,
    is_confirmed_sarvam_quota_exhaustion,
    sarvam_circuit_breaker,
)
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

    @property
    def is_quota_exhausted(self) -> bool:
        """Returns True only when Sarvam credit/quota exhaustion has been explicitly confirmed."""
        return bool(sarvam_circuit_breaker.is_quota_exhausted)

    def reset_quota_state(self, reason: str = "manual_reset") -> None:
        """Controlled recovery mechanism to restore Sarvam as primary after quota replenishment or reset."""
        sarvam_circuit_breaker.reset_quota_exhausted(reason=reason, reset_circuit=True)

    @staticmethod
    def _static_audio_fallback(
        clean_text: str,
        language_code: str,
        include_raw_bytes: bool = False,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Returns pre-rendered local static emergency audio without invoking Edge-TTS."""
        matched_key = audio_cache.match_text_to_key(clean_text)
        wav_bytes, b64_audio = audio_cache.get_wav_audio(matched_key)
        res: Dict[str, Any] = {
            "audio_base64": b64_audio,
            "format": "audio/wav",
            "language_code": language_code,
            "provider": "static_cache",
            "is_fallback": True,
            "matched_cache_key": matched_key,
        }
        res.update({k: v for k, v in extra.items() if v is not None})
        if include_raw_bytes:
            res["audio_bytes"] = wav_bytes
        return res

    async def _try_edge_tts_fallback(
        self,
        text: str,
        language_code: str = "mr-IN",
        speaker: str = "shubh",
        pace: float = 1.0,
        model: str = "bulbul:v3",
        codec: str = "mp3",
        include_raw_bytes: bool = False,
        require_quota_exhausted: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Attempts synthesis via free Microsoft Edge-TTS male neural voice.
        When called with require_quota_exhausted=True (all synthesize() paths),
        refuses both Edge-TTS synthesis and Edge cache reads unless
        sarvam_circuit_breaker.is_quota_exhausted is explicitly True.
        """
        if require_quota_exhausted and not sarvam_circuit_breaker.is_quota_exhausted:
            logger.warning(
                "[TTS Fallback] Blocked Edge-TTS/Edge-cache access because Sarvam quota_exhausted is False."
            )
            return None

        try:
            from backend.app.services.edge_tts_service import edge_tts_service, resolve_edge_voice
            from backend.app.services.audio_codec import audio_bytes_to_wav

            target_voice = resolve_edge_voice(language_code)
            edge_provider = "edge_tts"
            edge_model = "edge-tts"

            # Reuse ONLY matching Edge-TTS cache entries (never Sarvam cache entries)
            cached_edge = dynamic_tts_cache.get(
                text=text,
                language_code=language_code,
                speaker=target_voice,
                pace=pace,
                model=edge_model,
                codec=codec,
                include_raw_bytes=include_raw_bytes,
                provider=edge_provider,
                voice=target_voice,
            )
            if cached_edge:
                logger.info(
                    "[TTS Fallback] provider=%s voice=%s lang=%s is_fallback=True cached=True chars=%d",
                    edge_provider,
                    target_voice,
                    language_code,
                    len(text),
                )
                return cached_edge

            audio_bytes = await edge_tts_service.synthesize(
                text=text,
                language_code=language_code,
                voice=target_voice,
            )
            if audio_bytes and len(audio_bytes) > 200:
                if (codec or "").lower() == "wav":
                    audio_bytes = audio_bytes_to_wav(audio_bytes, target_rate=16000)
                b64_audio = base64.b64encode(audio_bytes).decode("ascii")
                dynamic_tts_cache.put(
                    text=text,
                    language_code=language_code,
                    speaker=target_voice,
                    pace=pace,
                    model=edge_model,
                    codec=codec,
                    audio_base64=b64_audio,
                    audio_bytes=audio_bytes,
                    provider=edge_provider,
                    voice=target_voice,
                )
                logger.info(
                    "[TTS Fallback] provider=%s voice=%s lang=%s is_fallback=True cached=False chars=%d",
                    edge_provider,
                    target_voice,
                    language_code,
                    len(text),
                )
                res = {
                    "audio_base64": b64_audio,
                    "format": f"audio/{codec}",
                    "language_code": language_code,
                    "provider": edge_provider,
                    "voice": target_voice,
                    "speaker": target_voice,
                    "model": edge_model,
                    "is_fallback": True,
                    "cached": False
                }
                if include_raw_bytes:
                    res["audio_bytes"] = audio_bytes
                return res
        except Exception as e:
            logger.warning("Edge-TTS fallback attempted but failed: %s", e)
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

        # 0. Check Dynamic Persistent TTS Cache under Sarvam identity only (0ms latency, 0 credit usage)
        cached_result = dynamic_tts_cache.get(
            text=clean_text,
            language_code=language_code,
            speaker=target_speaker,
            pace=pace,
            model=target_model,
            codec=output_audio_codec,
            include_raw_bytes=include_raw_bytes,
            provider="sarvam",
            voice=target_speaker,
        )
        if cached_result:
            logger.info(
                "[TTS Synthesize] provider=%s voice=%s lang=%s is_fallback=False cached=True chars=%d",
                cached_result.get("provider", "sarvam"),
                cached_result.get("voice", target_speaker),
                language_code,
                len(clean_text),
            )
            return cached_result

        # 1. Missing or unconfigured API key -> controlled static emergency audio ONLY (NEVER Edge-TTS)
        if not self.api_key or len(self.api_key.strip()) < 5:
            logger.warning(
                "SARVAM_API_KEY is not configured; returning static fallback without activating Edge-TTS."
            )
            if raise_on_error:
                raise SarvamAPIError("SARVAM_API_KEY is not configured.")
            return self._static_audio_fallback(
                clean_text,
                language_code,
                include_raw_bytes=include_raw_bytes,
                is_simulation=True,
                quota_exhausted=False,
                error="missing_api_key",
            )

        # 2. Check Circuit Breaker / confirmed quota-exhausted state
        can_exec = sarvam_circuit_breaker.can_execute()
        if sarvam_circuit_breaker.is_quota_exhausted and (
            not can_exec or sarvam_circuit_breaker.state != CircuitState.HALF_OPEN
        ):
            logger.warning(
                "Sarvam quota_exhausted is active (state=%s). Using Edge-TTS male fallback.",
                sarvam_circuit_breaker.state,
            )
            edge_res = await self._try_edge_tts_fallback(
                clean_text,
                language_code,
                target_speaker,
                pace,
                target_model,
                output_audio_codec,
                include_raw_bytes,
                require_quota_exhausted=True,
            )
            if edge_res:
                edge_res["circuit_open"] = not can_exec
                edge_res["quota_exhausted"] = True
                return edge_res

            return self._static_audio_fallback(
                clean_text,
                language_code,
                include_raw_bytes=include_raw_bytes,
                circuit_open=not can_exec,
                quota_exhausted=True,
                open_reason=sarvam_circuit_breaker.open_reason,
            )

        if not can_exec:
            logger.warning(
                "Sarvam Circuit Breaker is OPEN (reason=%s, quota_exhausted=False). "
                "Using static fallback; Edge-TTS will NOT activate.",
                sarvam_circuit_breaker.open_reason,
            )
            return self._static_audio_fallback(
                clean_text,
                language_code,
                include_raw_bytes=include_raw_bytes,
                circuit_open=True,
                quota_exhausted=False,
                open_reason=sarvam_circuit_breaker.open_reason,
            )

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
                    try:
                        res_json = response.json()
                    except Exception as json_err:
                        res_json = None
                        logger.error("Malformed JSON in Sarvam TTS HTTP 200 response: %s", json_err)

                    audios = res_json.get("audios") if isinstance(res_json, dict) else None
                    first_audio = audios[0] if isinstance(audios, list) and audios else None
                    b64_str = first_audio.strip() if isinstance(first_audio, str) else ""

                    raw_bytes = None
                    if b64_str:
                        try:
                            raw_bytes = base64.b64decode(b64_str)
                        except Exception:
                            raw_bytes = None
                            b64_str = ""

                    if b64_str and raw_bytes:
                        sarvam_circuit_breaker.record_success()

                        # Store in dynamic cache under Sarvam identity for future zero-credit retrieval
                        dynamic_tts_cache.put(
                            text=clean_text,
                            language_code=language_code,
                            speaker=target_speaker,
                            pace=pace,
                            model=target_model,
                            codec=output_audio_codec,
                            audio_base64=b64_str,
                            audio_bytes=raw_bytes,
                            provider="sarvam",
                            voice=target_speaker,
                        )

                        logger.info(
                            "[TTS Synthesize] provider=sarvam voice=%s lang=%s is_fallback=False cached=False chars=%d",
                            target_speaker,
                            language_code,
                            len(clean_text),
                        )
                        api_res = {
                            "audio_base64": b64_str,
                            "format": f"audio/{output_audio_codec}",
                            "language_code": language_code,
                            "provider": "sarvam",
                            "voice": target_speaker,
                            "speaker": target_speaker,
                            "model": target_model,
                            "is_fallback": False,
                            "request_id": res_json.get("request_id"),
                            "cached": False
                        }
                        if include_raw_bytes:
                            api_res["audio_bytes"] = raw_bytes
                        return api_res

                    # HTTP 200 with malformed body or empty audio -> NEVER activate Edge-TTS
                    malformed_msg = "Sarvam TTS returned HTTP 200 with malformed or empty audio payload."
                    logger.error(malformed_msg)
                    sarvam_circuit_breaker.record_failure(
                        status_code=200,
                        error_message=malformed_msg,
                        quota_exhausted=False,
                        reason="malformed_response",
                    )
                    if raise_on_error:
                        raise SarvamAPIError(malformed_msg, details={"status": 200})
                    return self._static_audio_fallback(
                        clean_text,
                        language_code,
                        include_raw_bytes=include_raw_bytes,
                        status_code=200,
                        quota_exhausted=False,
                        open_reason="malformed_response",
                        error=malformed_msg,
                    )

                # Non-200 Response: verify whether Sarvam explicitly confirmed credit/quota exhaustion
                raw_text = response.text if isinstance(getattr(response, "text", None), str) else ""
                resp_json = None
                json_fn = getattr(response, "json", None)
                if callable(json_fn):
                    try:
                        parsed = json_fn()
                        if isinstance(parsed, (dict, list)):
                            resp_json = parsed
                    except Exception:
                        resp_json = None

                err_msg = f"Sarvam TTS returned status {response.status_code}: {raw_text[:120]}"
                confirmed_quota, failure_reason = is_confirmed_sarvam_quota_exhaustion(
                    status_code=response.status_code,
                    response_body=raw_text,
                    error_message=err_msg,
                    response_json=resp_json,
                )
                logger.error("%s (quota_exhausted=%s, reason=%s)", err_msg, confirmed_quota, failure_reason)
                sarvam_circuit_breaker.record_failure(
                    status_code=response.status_code,
                    error_message=err_msg,
                    quota_exhausted=confirmed_quota,
                    reason=failure_reason,
                )

                if raise_on_error:
                    raise SarvamAPIError(err_msg, details={"status": response.status_code, "response": raw_text})

                if confirmed_quota:
                    edge_res = await self._try_edge_tts_fallback(
                        clean_text,
                        language_code,
                        target_speaker,
                        pace,
                        target_model,
                        output_audio_codec,
                        include_raw_bytes,
                        require_quota_exhausted=True,
                    )
                    if edge_res:
                        edge_res["status_code"] = response.status_code
                        edge_res["quota_exhausted"] = True
                        return edge_res

                # All non-quota errors (401/403, rate-limit 429, 5xx, invalid request, unverified 402)
                # fall back to controlled static audio cache ONLY (never Edge-TTS).
                return self._static_audio_fallback(
                    clean_text,
                    language_code,
                    include_raw_bytes=include_raw_bytes,
                    status_code=response.status_code,
                    quota_exhausted=confirmed_quota,
                    open_reason=failure_reason,
                    error=err_msg,
                )

        except SarvamAPIError:
            raise
        except httpx.TimeoutException as e:
            logger.error(f"Timeout calling Sarvam TTS: {e}")
            sarvam_circuit_breaker.record_failure(
                status_code=504,
                error_message=str(e),
                quota_exhausted=False,
                reason="timeout",
            )
            if raise_on_error:
                raise SarvamAPIError(f"Timeout calling Sarvam TTS: {e}")
            return self._static_audio_fallback(
                clean_text,
                language_code,
                include_raw_bytes=include_raw_bytes,
                quota_exhausted=False,
                open_reason="timeout",
                error=str(e),
            )
        except Exception as e:
            logger.error(f"Network error calling Sarvam TTS: {e}")
            sarvam_circuit_breaker.record_failure(
                status_code=502,
                error_message=str(e),
                quota_exhausted=False,
                reason="network_error",
            )
            if raise_on_error:
                raise SarvamAPIError(f"Network connection error to Sarvam TTS: {e}")
            return self._static_audio_fallback(
                clean_text,
                language_code,
                include_raw_bytes=include_raw_bytes,
                quota_exhausted=False,
                open_reason="network_error",
                error=str(e),
            )


# Global singleton
tts_client = SarvamTTSClient()
