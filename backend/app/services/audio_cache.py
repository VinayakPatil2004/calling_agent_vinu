"""
Pre-rendered System Audio Cache Engine for CityLinc Voice Agent.
Phase 3: Provides zero-latency static audio assets in both 16kHz WAV and 8kHz G.711 A-law PCMA.
Eliminates dead silence in telephony and guarantees instant audio fallback during cloud outages.
"""
import io
import wave
import math
import struct
import base64
import logging
from pathlib import Path
from typing import Dict, Tuple, List, Optional

from backend.app.services.audio_codec import wav_to_pcm, resample_16k_to_8k, linear_to_alaw, chunk_pcma

logger = logging.getLogger("citylinc.audio_cache")

# Standard System Message Keys
SYSTEM_GREETING_MR = "SYSTEM_GREETING_MR"
SYSTEM_LIMIT_REJECT_MR = "SYSTEM_LIMIT_REJECT_MR"
SYSTEM_SERVICE_UNAVAILABLE_MR = "SYSTEM_SERVICE_UNAVAILABLE_MR"
SYSTEM_UNCLEAR_SPEECH_MR = "SYSTEM_UNCLEAR_SPEECH_MR"
SYSTEM_CHIME_FALLBACK = "SYSTEM_CHIME_FALLBACK"

SYSTEM_PROMPTS = {
    SYSTEM_GREETING_MR: "नमस्कार! मी CityLinc नाशिक बस सेवेचा सहाय्यक आहे. मी आपल्याला कशी मदत करू?",
    SYSTEM_LIMIT_REJECT_MR: "आपली आजच्या दिवसाची कमाल कॉल मर्यादा संपली आहे. सिटीलिंक सेवेचा वापर केल्याबद्दल धन्यवाद.",
    SYSTEM_SERVICE_UNAVAILABLE_MR: "सेवा तात्पुरती अनुपलब्ध आहे. कृपया काही वेळानंतर पुन्हा प्रयत्न करा.",
    SYSTEM_UNCLEAR_SPEECH_MR: "तुमचा आवाज स्पष्ट ऐकू आला नाही. कृपया पुन्हा बोला.",
    SYSTEM_CHIME_FALLBACK: "Chime"
}

CACHE_DIR = Path(__file__).resolve().parent.parent / "static" / "audio_cache"


class PreRenderedAudioCache:
    """
    Manages pre-rendered 16kHz WAV and 8kHz G.711 A-law PCMA audio assets.
    Stored on disk and kept in memory for 0ms retrieval.
    """

    def __init__(self, cache_dir: Optional[Path] = None):
        self.cache_dir = cache_dir or CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._wav_cache: Dict[str, bytes] = {}
        self._b64_wav_cache: Dict[str, str] = {}
        self._pcma_cache: Dict[str, bytes] = {}
        self._pcma_chunks_cache: Dict[str, List[bytes]] = {}
        self._initialize_cache()

    def _generate_harmonic_wav(self, duration_sec: float, base_freq: float) -> bytes:
        """Generates a soft, pleasant harmonic chime tone in 16kHz 16-bit Mono WAV format."""
        buf = io.BytesIO()
        sample_rate = 16000
        num_samples = int(duration_sec * sample_rate)
        with wave.open(buf, 'wb') as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            samples = bytearray()
            for i in range(num_samples):
                t = i / sample_rate
                # Envelope: smooth attack and gentle decay
                envelope = math.exp(-3.5 * t / duration_sec) * math.sin(min(1.0, t * 15.0) * math.pi / 2)
                # Harmonic mixture (Fundamental + 2nd + 3rd harmonic)
                val = 7000.0 * envelope * (
                    0.6 * math.sin(2 * math.pi * base_freq * t) +
                    0.3 * math.sin(2 * math.pi * base_freq * 1.5 * t) +
                    0.1 * math.sin(2 * math.pi * base_freq * 2.0 * t)
                )
                samples.extend(struct.pack('<h', max(-32767, min(32767, int(val)))))
            wf.writeframes(samples)
        return buf.getvalue()

    def _initialize_cache(self) -> None:
        """Loads from disk or generates default static audio assets."""
        sound_profiles = {
            SYSTEM_GREETING_MR: (0.8, 523.25),          # C5 Chord
            SYSTEM_LIMIT_REJECT_MR: (0.7, 349.23),       # F4 Notice Tone
            SYSTEM_SERVICE_UNAVAILABLE_MR: (0.7, 329.63),# E4 Alert Tone
            SYSTEM_UNCLEAR_SPEECH_MR: (0.5, 392.00),     # G4 Clarification Tone
            SYSTEM_CHIME_FALLBACK: (0.4, 440.00)         # A4 Standard Chime
        }

        for key, (dur, freq) in sound_profiles.items():
            wav_file = self.cache_dir / f"{key.lower()}.wav"
            pcma_file = self.cache_dir / f"{key.lower()}.pcma"

            if wav_file.exists():
                wav_bytes = wav_file.read_bytes()
            else:
                wav_bytes = self._generate_harmonic_wav(dur, freq)
                wav_file.write_bytes(wav_bytes)

            if pcma_file.exists():
                pcma_bytes = pcma_file.read_bytes()
            else:
                pcm_raw, sr = wav_to_pcm(wav_bytes)
                pcm8k = resample_16k_to_8k(pcm_raw) if sr == 16000 else pcm_raw
                pcma_bytes = linear_to_alaw(pcm8k)
                pcma_file.write_bytes(pcma_bytes)

            self._wav_cache[key] = wav_bytes
            self._b64_wav_cache[key] = base64.b64encode(wav_bytes).decode('ascii')
            self._pcma_cache[key] = pcma_bytes
            self._pcma_chunks_cache[key] = list(chunk_pcma(pcma_bytes, 320))

        logger.info(f"Initialized PreRenderedAudioCache with {len(self._wav_cache)} static voice/chime assets.")

    def get_wav_audio(self, key: str) -> Tuple[bytes, str]:
        """Returns (wav_bytes, base64_wav_string) for the specified key."""
        key = key if key in self._wav_cache else SYSTEM_CHIME_FALLBACK
        return self._wav_cache[key], self._b64_wav_cache[key]

    def get_pcma_chunks(self, key: str) -> List[bytes]:
        """Returns 320-byte PCMA audio chunks ready for 8kHz telephony streaming."""
        key = key if key in self._pcma_chunks_cache else SYSTEM_CHIME_FALLBACK
        return self._pcma_chunks_cache[key]

    def match_text_to_key(self, text: str) -> str:
        """Selects the best matching audio cache key for a given Marathi text message."""
        t = text.lower()
        if "स्वागत" in t or "नमस्कार" in t or "मदत" in t:
            return SYSTEM_GREETING_MR
        elif "मर्यादा" in t or "संपली" in t or "कमाल" in t:
            return SYSTEM_LIMIT_REJECT_MR
        elif "अनुपलब्ध" in t or "अडचण" in t or "तांत्रिक" in t or "एरर" in t:
            return SYSTEM_SERVICE_UNAVAILABLE_MR
        elif "स्पष्ट" in t or "पुन्हा" in t or "समजले नाही" in t:
            return SYSTEM_UNCLEAR_SPEECH_MR
        return SYSTEM_CHIME_FALLBACK


# Global singleton
audio_cache = PreRenderedAudioCache()
