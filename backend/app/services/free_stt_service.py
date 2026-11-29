"""
Free Speech-to-Text (STT) Fallback Service for CityLinc Voice Agent.
Provides 100% free, zero-cost speech recognition for Marathi (mr-IN),
Hindi (hi-IN), and English (en-IN) via Google's free Web Speech recognition endpoint.
Acts as Tier 2 failover when Sarvam AI STT credits are exhausted (HTTP 402) or offline.
"""
import asyncio
import io
import logging
from typing import Optional, Dict, Any
try:
    import av
    HAS_AV = True
except ImportError:
    HAS_AV = False
    av = None

logger = logging.getLogger("citylinc.free_stt")

try:
    import speech_recognition as sr
    HAS_SPEECH_RECOGNITION = True
except ImportError:
    HAS_SPEECH_RECOGNITION = False
    logger.warning("speech_recognition library not installed. Free STT fallback unavailable.")


def decode_audio_to_pcm16k(audio_bytes: bytes) -> Optional[bytes]:
    """
    Decodes any audio container (WAV, WebM, Opus, MP4, MP3, OGG)
    and resamples to 16,000 Hz 16-bit mono PCM.
    """
    if not HAS_AV or av is None:
        logger.warning("PyAV library is not installed. Audio decoding unavailable.")
        return None
    if not audio_bytes or len(audio_bytes) < 100:
        return None
    try:
        container = av.open(io.BytesIO(audio_bytes))
        resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
        pcm_accumulator = bytearray()
        for frame in container.decode(audio=0):
            for resampled in resampler.resample(frame):
                pcm_accumulator.extend(bytes(resampled.planes[0]))
        return bytes(pcm_accumulator)
    except Exception as e:
        logger.warning(f"PyAV audio decode error for free STT: {e}")
        return None


class FreeSTTService:
    """
    Asynchronous Speech-to-Text Service using Google's free Web Speech API endpoint.
    Requires no API keys and operates with zero cloud credit fees.
    """

    def __init__(self, timeout_seconds: float = 4.0):
        self.timeout_seconds = timeout_seconds

    async def transcribe(
        self,
        audio_bytes: bytes,
        language_code: str = "mr-IN"
    ) -> Optional[Dict[str, Any]]:
        """
        Transcribes speech from audio bytes.
        Returns dict with 'transcript', 'language_code', 'provider' or None.
        """
        if not HAS_SPEECH_RECOGNITION:
            logger.warning("Cannot transcribe via Free STT: speech_recognition not available.")
            return None

        if not audio_bytes or len(audio_bytes) < 200:
            return None

        # Normalize target language code for Google STT
        lang = (language_code or "mr-IN").strip()
        if lang in ("mr", "mr-IN"):
            google_lang = "mr-IN"
        elif lang in ("hi", "hi-IN"):
            google_lang = "hi-IN"
        elif lang in ("en", "en-IN", "en-US"):
            google_lang = "en-IN"
        else:
            google_lang = "mr-IN"

        # 1. Decode container to 16kHz PCM mono in thread pool
        pcm_data = await asyncio.to_thread(decode_audio_to_pcm16k, audio_bytes)
        if not pcm_data or len(pcm_data) < 1600:  # At least 50ms of audio
            logger.warning(f"[Free-STT] Decoded PCM too short: {len(pcm_data) if pcm_data else 0} bytes.")
            return None

        # 2. Recognize using Google Free STT in thread executor
        def _recognize_sync() -> Optional[str]:
            r = sr.Recognizer()
            audio = sr.AudioData(pcm_data, 16000, 2)
            try:
                # Attempt primary language
                return r.recognize_google(audio, language=google_lang)
            except sr.UnknownValueError:
                logger.debug(f"[Free-STT] Speech unintelligible in {google_lang}.")
                return None
            except sr.RequestError as re:
                logger.warning(f"[Free-STT] Google recognition service request error: {re}")
                return None
            except Exception as ex:
                logger.warning(f"[Free-STT] Unexpected recognition error: {ex}")
                return None

        try:
            transcript = await asyncio.wait_for(
                asyncio.to_thread(_recognize_sync),
                timeout=self.timeout_seconds
            )

            if transcript and transcript.strip():
                clean_text = transcript.strip()
                logger.info(
                    f"[Free-STT Success] Transcribed ({google_lang}): '{clean_text}' "
                    f"({len(clean_text)} chars) via Google Free STT"
                )
                return {
                    "transcript": clean_text,
                    "language_code": google_lang,
                    "provider": "google_free",
                    "is_fallback": True
                }
            return None

        except asyncio.TimeoutError:
            logger.warning(f"[Free-STT Timeout] Speech recognition exceeded {self.timeout_seconds}s limit.")
            return None
        except Exception as e:
            logger.error(f"[Free-STT Error] Failed transcription: {e}")
            return None


# Global Singleton Instance
free_stt_service = FreeSTTService()
