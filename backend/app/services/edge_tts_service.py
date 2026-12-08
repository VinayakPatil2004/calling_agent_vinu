"""
Microsoft Edge-TTS Free Neural Voice Fallback Service for CityLinc Voice Agent.
Provides 100% free, unlimited, zero-cost high-fidelity neural voice synthesis
for Marathi (mr-IN), Hindi (hi-IN), and English (en-IN).
Acts as Tier 2 failover when Sarvam AI credits are exhausted (HTTP 402) or offline.
"""
import asyncio
import logging
from typing import Optional, Dict

logger = logging.getLogger("citylinc.edge_tts")

try:
    import edge_tts
    HAS_EDGE_TTS = True
except ImportError:
    HAS_EDGE_TTS = False
    logger.warning("edge-tts library not installed. Free neural fallback unavailable.")

# Microsoft Neural Voice Mapping for Indian Languages
DEFAULT_EDGE_VOICES: Dict[str, str] = {
    "mr-IN": "mr-IN-AarohiNeural",  # Marathi Female Neural
    "hi-IN": "hi-IN-SwaraNeural",   # Hindi Female Neural
    "en-IN": "en-IN-NeerjaNeural"   # Indian English Female Neural
}

MALE_EDGE_VOICES: Dict[str, str] = {
    "mr-IN": "mr-IN-ManoharNeural", # Marathi Male Neural
    "hi-IN": "hi-IN-MadhurNeural",  # Hindi Male Neural
    "en-IN": "en-IN-PrabhatNeural"  # Indian English Male Neural
}


def resolve_edge_voice(language_code: str = "mr-IN", voice: Optional[str] = None) -> str:
    """Resolves explicit Edge-TTS voice or consistent male voice for the target language."""
    if voice and str(voice).strip():
        return str(voice).strip()
    return MALE_EDGE_VOICES.get(language_code, MALE_EDGE_VOICES["mr-IN"])


class EdgeTTSService:
    """
    Asynchronous Edge-TTS Synthesis Service with timeout protection.
    Produces high-quality MP3 audio with zero cloud subscription fees.
    """

    def __init__(self, default_voices: Optional[Dict[str, str]] = None, timeout_seconds: float = 4.5):
        self.voices = default_voices or MALE_EDGE_VOICES
        self.timeout_seconds = timeout_seconds

    async def synthesize(
        self,
        text: str,
        language_code: str = "mr-IN",
        voice: Optional[str] = None
    ) -> Optional[bytes]:
        """
        Synthesizes text into MP3 audio bytes using Edge-TTS.
        Returns None if synthesis fails or times out.
        """
        if not HAS_EDGE_TTS:
            logger.warning("Cannot synthesize via Edge-TTS: library not available.")
            return None

        clean_text = text.strip()
        if not clean_text:
            return None

        target_voice = (
            voice.strip()
            if isinstance(voice, str) and voice.strip()
            else self.voices.get(language_code, MALE_EDGE_VOICES["mr-IN"])
        )

        try:
            async def _generate() -> bytes:
                communicate = edge_tts.Communicate(clean_text, target_voice)
                audio_chunks = []
                async for chunk in communicate.stream():
                    if chunk.get("type") == "audio" and chunk.get("data"):
                        audio_chunks.append(chunk["data"])
                return b"".join(audio_chunks)

            # Enforce strict timeout budget
            audio_data = await asyncio.wait_for(_generate(), timeout=self.timeout_seconds)
            if audio_data and len(audio_data) > 200:
                logger.info(
                    "[Edge-TTS Success] provider=edge_tts voice=%s lang=%s bytes=%d chars=%d",
                    target_voice,
                    language_code,
                    len(audio_data),
                    len(clean_text),
                )
                return audio_data
            else:
                logger.warning(
                    "[Edge-TTS Empty] provider=edge_tts voice=%s lang=%s bytes=%d",
                    target_voice,
                    language_code,
                    len(audio_data) if audio_data else 0,
                )
                return None

        except asyncio.TimeoutError:
            logger.error(
                "[Edge-TTS Timeout] provider=edge_tts voice=%s lang=%s timeout=%.1fs",
                target_voice,
                language_code,
                self.timeout_seconds,
            )
            return None
        except Exception as e:
            logger.error(
                "[Edge-TTS Error] provider=edge_tts voice=%s lang=%s error=%s",
                target_voice,
                language_code,
                e,
            )
            return None


# Global Singleton Instance
edge_tts_service = EdgeTTSService()
