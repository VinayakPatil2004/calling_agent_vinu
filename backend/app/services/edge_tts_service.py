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


class EdgeTTSService:
    """
    Asynchronous Edge-TTS Synthesis Service with timeout protection.
    Produces high-quality MP3 audio with zero cloud subscription fees.
    """

    def __init__(self, default_voices: Optional[Dict[str, str]] = None, timeout_seconds: float = 4.5):
        self.voices = default_voices or DEFAULT_EDGE_VOICES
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

        target_voice = voice or self.voices.get(language_code, "mr-IN-AarohiNeural")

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
                    f"[Edge-TTS Success] Generated {len(audio_data)} bytes MP3 via {target_voice} "
                    f"for text: '{clean_text[:35]}...'"
                )
                return audio_data
            else:
                logger.warning(f"[Edge-TTS Empty] Output too small: {len(audio_data) if audio_data else 0} bytes.")
                return None

        except asyncio.TimeoutError:
            logger.error(f"[Edge-TTS Timeout] Exceeded {self.timeout_seconds}s limit for: '{clean_text[:30]}...'")
            return None
        except Exception as e:
            logger.error(f"[Edge-TTS Error] Failed synthesis: {e}")
            return None


# Global Singleton Instance
edge_tts_service = EdgeTTSService()
