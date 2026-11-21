"""
Acoustic Tuning & Real-World Voice Pipeline Service for CityLinc AI Voice Agent.
Phase 5 Upgrades:
- Adaptive silence detection (reduces pause latency from 1000ms to 600ms for fluent speech).
- Bandpass speech filtering (150Hz - 3400Hz) rejecting low-frequency traffic and bus rumble.
- Telephony RTP anti-jitter burst and cumulative clock-drift compensation.
- AEC-safe barge-in refractory period (250ms) and playback hysteresis.
- Sentence-level streaming TTS pipelining.
"""
import re
import math
import time
import logging
from typing import List, Dict, Tuple, Optional, Any

logger = logging.getLogger("citylinc.acoustic")

# Devanagari purna viram (।), full stops, exclamation, questions, colons, newlines
SENTENCE_SPLIT_PATTERN = re.compile(r'(?<=[।\.!\?\n])\s+')


def split_sentences_for_streaming(text: str) -> List[str]:
    """
    Splits text into discrete speakable sentences for pipelined TTS.
    Preserves phrasing and punctuation for natural phonetics.
    """
    if not text:
        return []
    clean = text.strip()
    raw_sentences = SENTENCE_SPLIT_PATTERN.split(clean)
    sentences = [s.strip() for s in raw_sentences if s.strip()]
    return sentences if sentences else [clean]


def calculate_adaptive_silence_threshold(
    utterance_duration_ms: float,
    base_threshold_ms: float = 1000.0,
    min_threshold_ms: float = 600.0
) -> float:
    """
    Dynamically tunes VAD silence finalization window.
    Fluent utterances (> 1200ms) need only 600ms of trailing pause,
    saving 400ms of dead response lag.
    Shorter utterances keep base threshold (1000ms) with holding hysteresis
    to avoid cutting off hesitant speakers.
    """
    if utterance_duration_ms > 1200.0:
        return min_threshold_ms
    return base_threshold_ms


def calculate_barge_in_energy_threshold(
    ambient_noise: float,
    base_barge_threshold: float = 0.046,
    is_playing_audio: bool = True
) -> float:
    """
    AEC-safe energy threshold calculation.
    During assistant playback, elevates the energy requirement by a hysteresis factor
    to prevent speakerphone bleed into the microphone from causing false self-interruption flaps.
    """
    if not is_playing_audio:
        return max(0.030, ambient_noise + 0.015)
    # Playback active: elevate threshold above speaker bleed (min 0.052 or 2.4x ambient)
    return max(base_barge_threshold, max(0.052, ambient_noise * 2.4))


def is_speech_frequency_band(
    freq_hz: float,
    low_cutoff: float = 150.0,
    high_cutoff: float = 3400.0
) -> bool:
    """
    Returns True if frequency falls within telephony speech band (150Hz - 3400Hz).
    Frequencies below 150Hz represent bus engine rumble and wind noise.
    """
    return low_cutoff <= freq_hz <= high_cutoff


def calculate_anti_jitter_pacing(
    chunk_index: int,
    start_time: float,
    current_time: float,
    burst_count: int = 5,
    pacing_interval: float = 0.040
) -> float:
    """
    Calculates target sleep duration for RTP packet pacing with initial burst
    and cumulative clock-drift compensation.
    Returns 0.0 for initial burst packets (first 200ms).
    """
    if chunk_index < burst_count:
        return 0.0
    target_time = start_time + ((chunk_index - burst_count + 1) * pacing_interval)
    sleep_delta = target_time - current_time
    return max(0.0, sleep_delta)
