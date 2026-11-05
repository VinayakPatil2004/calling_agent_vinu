"""
Production Telephony Voice Activity Detector & Acoustic Echo Calibrator.
Engineered for Exotel Narrowband Telephony (8000 Hz, 16-bit signed Linear PCM, mono).

Solves:
1. False barge-in on bot acoustic echo leaking into handset microphone.
2. False barge-in on mechanical contact thumps (ear rubs, cheek friction up to RMS 8000+).
3. False barge-in on ambient vehicle / street noise and fan hum (RMS 200-400).
4. Transient clicks and plosive pops.
5. Syllable loss on initial caller speech onset via multi-frame preroll buffering.
6. Rapid re-interruption cycling via hysteresis and post-interruption cooldown.
"""
import time
import struct
import math
from typing import Optional, List, Dict, Any, Tuple
from dataclasses import dataclass, field
import webrtcvad

from backend.app.services.audio_codec import calculate_pcm_rms, resample_8k_to_16k


@dataclass
class TelephonyFrameMetrics:
    rms: float
    peak: int
    zcr: float
    crest_factor: float
    webrtc_speech: bool
    is_physical_speech: bool
    noise_floor: float
    echo_floor: float
    effective_threshold: float
    is_candidate: bool


@dataclass
class VADDecision:
    is_candidate: bool
    is_barge_in: bool
    is_speech_active: bool
    is_utterance_complete: bool
    preroll_bytes_16k: bytes
    metrics: TelephonyFrameMetrics


class TelephonyVADState:
    """Per-session isolated VAD and Barge-In state."""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.noise_floor: float = 40.0
        self.consecutive_candidate_frames: int = 0
        self.consecutive_silence_frames: int = 0
        self.accumulated_candidate_sec: float = 0.0
        self.accumulated_silence_sec: float = 0.0
        self.speech_active: bool = False
        self.preroll_buffer_16k: bytearray = bytearray()
        self.last_interrupt_time: float = 0.0
        self.playback_start_time: float = 0.0
        self.playback_last_chunk_time: float = 0.0
        self.playback_expected_rms: float = 0.0
        self.recent_outbound_history: List[Tuple[float, float]] = []  # (timestamp, rms)
        self.inbound_frame_count: int = 0


class TelephonyVAD:
    """
    Robust Multi-Feature Telephony Voice Activity Detector.
    Calibrated against real-world Exotel carrier telephony audio.
    """

    def __init__(self):
        # WebRTC VAD modes:
        # Mode 2: Aggressive for standard caller VAD (preserves soft speech)
        # Mode 3: Very aggressive for barge-in candidate classification during bot playback
        self.vad_normal = webrtcvad.Vad(2)
        self.vad_bargein = webrtcvad.Vad(3)

        # Baseline thresholds
        self.MIN_SPEECH_RMS_BASE = 200.0
        self.MIN_BARGEIN_RMS_BASE = 260.0
        self.SNR_RATIO_NORMAL = 2.0
        self.SNR_RATIO_BARGEIN = 2.5
        self.ECHO_COUPLING_FACTOR = 0.045  # Mobile phone acoustic echo coupling (~-27 dB)
        self.MAX_ECHO_FLOOR = 520.0        # Max realistic telecom echo floor
        self.ECHO_MARGIN_FACTOR = 1.15     # 15% margin above echo floor
        self.PLAYBACK_GUARD_SEC = 0.250    # 250ms grace window at start of bot speech
        self.INTERRUPT_COOLDOWN_SEC = 0.400 # 400ms cooldown after an interruption
        self.REQUIRED_BARGEIN_CONSECUTIVE_FRAMES = 3  # 3 frames (~60ms of 20ms audio, ~120ms of 40ms audio)
        self.SILENCE_DURATION_ENDPOINT_SEC = 0.440  # 440ms authoritative trailing silence duration

    def record_playback_start(self, state: TelephonyVADState, expected_rms: float = 0.0) -> None:
        """Records the timestamp when bot playback began and expected playback RMS."""
        now = time.time()
        state.playback_start_time = now
        state.playback_last_chunk_time = now
        state.playback_expected_rms = expected_rms
        if expected_rms > 0.0:
            state.recent_outbound_history.append((now, expected_rms))

    def record_outbound_chunk(self, state: TelephonyVADState, outbound_pcm8k: bytes) -> None:
        """Tracks the energy envelope of outbound chunks sent to Exotel."""
        now = time.time()
        state.playback_last_chunk_time = now
        rms = calculate_pcm_rms(outbound_pcm8k)
        state.recent_outbound_history.append((now, rms))
        # Keep only the last 0.8 seconds (covers carrier round-trip delay window)
        cutoff = now - 0.8
        state.recent_outbound_history = [(t, r) for t, r in state.recent_outbound_history if t >= cutoff]

    def _get_recent_outbound_rms(self, state: TelephonyVADState) -> float:
        """
        Returns the peak outbound RMS in the telecom round-trip window (0ms-700ms ago).
        Includes the expected playback RMS for immediate protection on frame 1.
        """
        now = time.time()
        # Look back 0.0s to 0.70s for acoustic echo arrival
        valid = [r for t, r in state.recent_outbound_history if (now - 0.70) <= t <= now]
        peak = max(valid) if valid else 0.0
        if peak == 0.0 and state.playback_expected_rms > 0.0:
            peak = state.playback_expected_rms
        return peak

    def analyze_frame_features(
        self,
        raw_pcm8k: bytes,
        is_bot_speaking: bool
    ) -> Tuple[float, int, float, float, bool, bool]:
        """
        Computes physical signal characteristics: RMS, Peak, ZCR, Crest Factor,
        and WebRTC VAD classification.
        """
        num_samples = len(raw_pcm8k) // 2
        if num_samples == 0:
            return 0.0, 0, 0.0, 0.0, False, False

        samples = struct.unpack(f"<{num_samples}h", raw_pcm8k[:num_samples * 2])
        rms = (sum(s * s for s in samples) / num_samples) ** 0.5
        peak = max(abs(s) for s in samples)
        crest = peak / (rms + 1e-6)

        # Zero-Crossing Rate
        zcr = 0
        for i in range(1, num_samples):
            if (samples[i] >= 0 and samples[i - 1] < 0) or (samples[i] < 0 and samples[i - 1] >= 0):
                zcr += 1
        zcr_rate = zcr / (num_samples - 1) if num_samples > 1 else 0.0

        # Physical speech acoustic bounds:
        # 1. Reject mechanical contact thump / ear rub (ZCR < 0.022, peak > 2200)
        # 2. Reject pure high-frequency line hiss / static (ZCR > 0.55)
        # 3. Reject impulsive clicks/pops (Crest factor > 7.5)
        is_not_ear_rub = not (zcr_rate < 0.022 and peak > 2200)
        is_not_high_hiss = zcr_rate <= 0.55
        is_not_impulsive_click = crest <= 7.5
        is_physical_speech = is_not_ear_rub and is_not_high_hiss and is_not_impulsive_click

        # WebRTC VAD on 20ms sub-frames (320 bytes = 160 samples at 8kHz)
        vad_engine = self.vad_bargein if is_bot_speaking else self.vad_normal
        v_votes = []
        for offset in range(0, len(raw_pcm8k) - 320 + 1, 320):
            sub = raw_pcm8k[offset:offset + 320]
            try:
                v_votes.append(vad_engine.is_speech(sub, 8000))
            except Exception:
                pass

        webrtc_speech = (sum(v_votes) / len(v_votes) >= 0.5) if v_votes else False

        return rms, peak, zcr_rate, crest, webrtc_speech, is_physical_speech

    def process_inbound_chunk(
        self,
        state: TelephonyVADState,
        raw_pcm8k: bytes,
        is_bot_speaking: bool
    ) -> VADDecision:
        """
        Evaluates one inbound audio chunk from Exotel.
        Returns a VADDecision specifying whether candidate speech, barge-in,
        or utterance completion occurred.
        """
        now = time.time()
        state.inbound_frame_count += 1
        rms, peak, zcr, crest, webrtc_speech, is_physical = self.analyze_frame_features(
            raw_pcm8k, is_bot_speaking
        )

        # Dynamic noise floor update during quiet periods
        if not webrtc_speech and rms < 160.0 and not is_bot_speaking:
            state.noise_floor = 0.96 * state.noise_floor + 0.04 * rms
            state.noise_floor = max(15.0, min(220.0, state.noise_floor))

        # Acoustic echo estimation based on recent outbound TTS playout
        # Applies during active bot speech and across the carrier acoustic playback tail (200ms)
        time_since_chunk = now - state.playback_last_chunk_time
        is_in_playback_tail = (time_since_chunk < 0.200)
        has_recent_playback = is_bot_speaking or is_in_playback_tail
        outbound_peak_rms = self._get_recent_outbound_rms(state) if has_recent_playback else 0.0

        if is_bot_speaking:
            echo_floor = min(self.MAX_ECHO_FLOOR, outbound_peak_rms * self.ECHO_COUPLING_FACTOR)
        elif is_in_playback_tail and outbound_peak_rms > 0.0:
            decay = max(0.0, 1.0 - (time_since_chunk / 0.200))
            echo_floor = min(self.MAX_ECHO_FLOOR, outbound_peak_rms * self.ECHO_COUPLING_FACTOR * decay)
        else:
            echo_floor = 0.0

        # Compute dynamic threshold
        if is_bot_speaking:
            in_guard_window = (now - state.playback_start_time) < self.PLAYBACK_GUARD_SEC
            in_cooldown = (now - state.last_interrupt_time) < self.INTERRUPT_COOLDOWN_SEC

            # During initial 250ms playback startup, require higher energy margin above echo floor
            effective_min = max(600.0, echo_floor * 1.20) if in_guard_window else self.MIN_BARGEIN_RMS_BASE
            threshold = max(
                effective_min,
                state.noise_floor * self.SNR_RATIO_BARGEIN,
                echo_floor * self.ECHO_MARGIN_FACTOR
            )
        else:
            in_guard_window = False
            in_cooldown = False
            threshold = max(
                self.MIN_SPEECH_RMS_BASE,
                state.noise_floor * self.SNR_RATIO_NORMAL
            )

        # Check candidate speech criteria:
        # 1. Amplitude energy exceeds dynamic threshold
        # 2. WebRTC VAD confirms human vocal tract characteristics
        # 3. ZCR and crest factor satisfy physical speech bounds
        is_candidate = (rms >= threshold) and webrtc_speech and is_physical

        pcm16k = resample_8k_to_16k(raw_pcm8k)
        frame_duration_sec = (len(raw_pcm8k) // 2) / 8000.0

        is_barge_in = False
        is_utterance_complete = False
        preroll_to_return = b""

        # ----------------------------------------------------------------------
        # CASE 1: BOT IS SPEAKING -> BARGE-IN INTERRUPTION LOGIC
        # ----------------------------------------------------------------------
        if is_bot_speaking:
            if is_candidate and not in_cooldown:
                state.consecutive_candidate_frames += 1
                state.accumulated_candidate_sec += frame_duration_sec
                state.preroll_buffer_16k.extend(pcm16k)

                # Require sustained candidate speech (~100-120ms):
                # 3 frames of 40ms (~120ms) or 5 frames of 20ms (~100ms)
                req_frames = 5 if frame_duration_sec < 0.030 else self.REQUIRED_BARGEIN_CONSECUTIVE_FRAMES
                if (
                    state.consecutive_candidate_frames >= req_frames
                    or state.accumulated_candidate_sec >= 0.095
                ):
                    is_barge_in = True
                    state.last_interrupt_time = now
                    state.speech_active = True
                    state.consecutive_silence_frames = 0
                    state.accumulated_silence_sec = 0.0
                    preroll_to_return = bytes(state.preroll_buffer_16k)
                    state.preroll_buffer_16k.clear()
                    state.consecutive_candidate_frames = 0
                    state.accumulated_candidate_sec = 0.0
            else:
                # Reset candidate counter on drop below threshold
                state.consecutive_candidate_frames = 0
                state.accumulated_candidate_sec = 0.0
                state.preroll_buffer_16k.clear()
                state.preroll_buffer_16k.clear()

        # ----------------------------------------------------------------------
        # CASE 2: BOT IS IDLE -> NORMAL CALLER VAD & UTTERANCE ENDPOINTING
        # ----------------------------------------------------------------------
        else:
            if is_candidate:
                if not state.speech_active:
                    state.speech_active = True
                state.consecutive_silence_frames = 0
                state.accumulated_silence_sec = 0.0
            else:
                if state.speech_active:
                    state.consecutive_silence_frames += 1
                    state.accumulated_silence_sec += frame_duration_sec
                    # Complete utterance strictly when accumulated trailing silence reaches configured duration (e.g. 0.440s)
                    # Natural 200ms and 300ms inter-word pauses are safely preserved
                    if state.accumulated_silence_sec >= (self.SILENCE_DURATION_ENDPOINT_SEC - 0.005):
                        is_utterance_complete = True
                        state.speech_active = False
                        state.consecutive_silence_frames = 0
                        state.accumulated_silence_sec = 0.0

        metrics = TelephonyFrameMetrics(
            rms=round(rms, 1),
            peak=peak,
            zcr=round(zcr, 3),
            crest_factor=round(crest, 2),
            webrtc_speech=webrtc_speech,
            is_physical_speech=is_physical,
            noise_floor=round(state.noise_floor, 1),
            echo_floor=round(echo_floor, 1),
            effective_threshold=round(threshold, 1),
            is_candidate=is_candidate
        )

        return VADDecision(
            is_candidate=is_candidate,
            is_barge_in=is_barge_in,
            is_speech_active=state.speech_active,
            is_utterance_complete=is_utterance_complete,
            preroll_bytes_16k=preroll_to_return,
            metrics=metrics
        )


# Global singleton VAD engine
telephony_vad = TelephonyVAD()
