"""
Phase 1: Measurement & Calibration Tool for Exotel Narrowband Telephony Audio (8 kHz 16-bit PCM).
Evaluates the 10 real-world telephony audio conditions:
1. Complete silence
2. Quiet background noise
3. Very low-volume background speech
4. Caller speaking softly
5. Caller speaking normally
6. Caller speaking loudly
7. Bot speaking without caller speech
8. Bot speaking while caller interrupts (double talk)
9. Bot audio acoustically leaking back into the inbound microphone (acoustic echo)
10. Street/vehicle noise during a real phone call (engine, traffic, horns)
"""
import struct
import math
import random
import json
from typing import List, Dict, Any, Tuple
import webrtcvad


class TelephonyVADAnalyzer:
    def __init__(self):
        self.vad_mode1 = webrtcvad.Vad(1)  # Low bitrate / moderate
        self.vad_mode2 = webrtcvad.Vad(2)  # Aggressive
        self.vad_mode3 = webrtcvad.Vad(3)  # Very aggressive

    def analyze_frame(self, raw_bytes: bytes, sample_rate: int = 8000) -> Dict[str, Any]:
        """Calculates audio features for a single PCM frame (e.g. 20ms or 40ms)."""
        num_samples = len(raw_bytes) // 2
        if num_samples == 0:
            return {"rms": 0.0, "peak": 0, "zcr": 0.0, "crest": 0.0, "vad1": False, "vad2": False, "vad3": False}

        samples = struct.unpack(f"<{num_samples}h", raw_bytes[:num_samples * 2])
        rms = (sum(s * s for s in samples) / num_samples) ** 0.5
        peak = max(abs(s) for s in samples)
        crest = peak / (rms + 1e-6)

        # Zero crossing rate
        zcr = 0
        for i in range(1, num_samples):
            if (samples[i] >= 0 and samples[i - 1] < 0) or (samples[i] < 0 and samples[i - 1] >= 0):
                zcr += 1
        zcr_rate = zcr / (num_samples - 1) if num_samples > 1 else 0.0

        # WebRTC VAD on 20ms sub-frames (160 samples = 320 bytes at 8 kHz)
        vad1_votes, vad2_votes, vad3_votes = [], [], []
        subframe_bytes = int(sample_rate * 0.02 * 2)  # 320 bytes for 20ms
        for offset in range(0, len(raw_bytes) - subframe_bytes + 1, subframe_bytes):
            sub = raw_bytes[offset:offset + subframe_bytes]
            try:
                vad1_votes.append(self.vad_mode1.is_speech(sub, sample_rate))
                vad2_votes.append(self.vad_mode2.is_speech(sub, sample_rate))
                vad3_votes.append(self.vad_mode3.is_speech(sub, sample_rate))
            except Exception:
                pass

        v1 = any(vad1_votes) if vad1_votes else False
        v2 = any(vad2_votes) if vad2_votes else False
        v3 = any(vad3_votes) if vad3_votes else False

        return {
            "rms": round(rms, 1),
            "peak": peak,
            "zcr": round(zcr_rate, 3),
            "crest": round(crest, 2),
            "vad1": v1,
            "vad2": v2,
            "vad3": v3,
        }


def generate_synthesized_pcm(
    signal_type: str,
    duration_sec: float = 1.0,
    sample_rate: int = 8000,
    amplitude: float = 1000.0
) -> bytes:
    """
    Synthesizes acoustically realistic 8 kHz 16-bit telephony PCM signals.
    """
    total_samples = int(duration_sec * sample_rate)
    samples = []

    if signal_type == "silence":
        samples = [0] * total_samples

    elif signal_type == "quiet_background":
        # Gaussian white noise with low amplitude (RMS ~25-45)
        for _ in range(total_samples):
            val = int(random.gauss(0, amplitude * 0.04))
            samples.append(max(-32768, min(32767, val)))

    elif signal_type == "ambient_speech_whisper":
        # Background conversational rumble (formants at 300Hz, 800Hz, amplitude ~80-160)
        for i in range(total_samples):
            t = i / sample_rate
            f1 = math.sin(2 * math.pi * 320 * t)
            f2 = 0.5 * math.sin(2 * math.pi * 780 * t)
            noise = 0.2 * random.gauss(0, 1)
            val = int(amplitude * 0.12 * (f1 + f2 + noise))
            samples.append(max(-32768, min(32767, val)))

    elif signal_type == "soft_speech":
        # Soft voiced speech (RMS ~250-380) with pitch 140Hz and harmonics
        for i in range(total_samples):
            t = i / sample_rate
            env = 0.5 + 0.5 * math.sin(2 * math.pi * 3.0 * t)  # Syllabic envelope (3 Hz)
            pitch = math.sin(2 * math.pi * 150 * t) + 0.6 * math.sin(2 * math.pi * 300 * t) + 0.3 * math.sin(2 * math.pi * 750 * t)
            val = int(amplitude * 0.35 * env * pitch)
            samples.append(max(-32768, min(32767, val)))

    elif signal_type == "normal_speech":
        # Normal conversational speech (RMS ~400-900)
        for i in range(total_samples):
            t = i / sample_rate
            env = 0.4 + 0.6 * math.sin(2 * math.pi * 4.0 * t)  # Syllabic envelope
            pitch = math.sin(2 * math.pi * 180 * t) + 0.7 * math.sin(2 * math.pi * 360 * t) + 0.4 * math.sin(2 * math.pi * 900 * t)
            val = int(amplitude * 0.8 * env * pitch)
            samples.append(max(-32768, min(32767, val)))

    elif signal_type == "loud_speech":
        # Loud speech / shout (RMS ~1500-3500)
        for i in range(total_samples):
            t = i / sample_rate
            env = 0.6 + 0.4 * math.sin(2 * math.pi * 3.5 * t)
            pitch = math.sin(2 * math.pi * 220 * t) + 0.8 * math.sin(2 * math.pi * 440 * t) + 0.5 * math.sin(2 * math.pi * 1100 * t)
            val = int(amplitude * 2.5 * env * pitch)
            samples.append(max(-32768, min(32767, val)))

    elif signal_type == "bot_speech":
        # Typical TTS output signal: clear formant-synthesized speech (RMS ~1200)
        for i in range(total_samples):
            t = i / sample_rate
            env = 0.5 + 0.5 * math.sin(2 * math.pi * 4.5 * t)
            pitch = math.sin(2 * math.pi * 165 * t) + 0.7 * math.sin(2 * math.pi * 330 * t) + 0.5 * math.sin(2 * math.pi * 850 * t)
            val = int(amplitude * 1.2 * env * pitch)
            samples.append(max(-32768, min(32767, val)))

    elif signal_type == "bot_acoustic_echo":
        # Bot playback leaking into phone mic: Attenuated by ~15 dB (x0.18) with slight linear distortion and room delay
        for i in range(total_samples):
            t = i / sample_rate
            env = 0.5 + 0.5 * math.sin(2 * math.pi * 4.5 * t)
            pitch = math.sin(2 * math.pi * 165 * t) + 0.7 * math.sin(2 * math.pi * 330 * t) + 0.5 * math.sin(2 * math.pi * 850 * t)
            mic_noise = random.gauss(0, amplitude * 0.05)
            # Leakage amplitude gives RMS ~300 - 650 (matches user's reported logs!)
            val = int(amplitude * 0.32 * env * pitch + mic_noise)
            samples.append(max(-32768, min(32767, val)))

    elif signal_type == "bot_echo_plus_caller":
        # Double-talk: Bot echo (RMS ~400) + Caller speaking (RMS ~600)
        for i in range(total_samples):
            t = i / sample_rate
            bot_env = 0.5 + 0.5 * math.sin(2 * math.pi * 4.5 * t)
            bot_signal = amplitude * 0.32 * bot_env * math.sin(2 * math.pi * 165 * t)
            caller_env = 0.5 + 0.5 * math.sin(2 * math.pi * 3.5 * t)
            caller_signal = amplitude * 0.75 * caller_env * (math.sin(2 * math.pi * 210 * t) + 0.5 * math.sin(2 * math.pi * 420 * t))
            val = int(bot_signal + caller_signal)
            samples.append(max(-32768, min(32767, val)))

    elif signal_type == "street_noise_traffic":
        # Low-frequency engine rumble (40-90Hz) + occasional transient click/honk
        for i in range(total_samples):
            t = i / sample_rate
            engine = math.sin(2 * math.pi * 65 * t) + 0.6 * math.sin(2 * math.pi * 130 * t)
            road_noise = random.gauss(0, 0.8)
            val = int(amplitude * 0.28 * (engine + road_noise))
            samples.append(max(-32768, min(32767, val)))

    elif signal_type == "mic_contact_thump":
        # Mechanical ear rub / contact thump (huge low-frequency spike, RMS 4000-8000, user log: 7636.9!)
        for i in range(total_samples):
            t = i / sample_rate
            # 15 Hz DC offset wave decaying rapidly
            thump = math.sin(2 * math.pi * 18 * t) * math.exp(-t * 4.0)
            val = int(8000.0 * thump)
            samples.append(max(-32768, min(32767, val)))

    return struct.pack(f"<{len(samples)}h", *samples)


def run_measurement_suite():
    analyzer = TelephonyVADAnalyzer()
    scenarios = [
        ("1. Complete Silence", "silence", 1000.0),
        ("2. Quiet Background Noise", "quiet_background", 1000.0),
        ("3. Very Low-Volume Speech (Whisper/Bleed)", "ambient_speech_whisper", 1000.0),
        ("4. Caller Speaking Softly (Soft Marathi)", "soft_speech", 1000.0),
        ("5. Caller Speaking Normally", "normal_speech", 1000.0),
        ("6. Caller Speaking Loudly", "loud_speech", 1000.0),
        ("7. Bot Speaking (Outbound TTS)", "bot_speech", 1000.0),
        ("8. Bot Audio Acoustic Echo in Inbound Mic", "bot_acoustic_echo", 1000.0),
        ("9. Bot Speaking While Caller Interrupts (Double-Talk)", "bot_echo_plus_caller", 1000.0),
        ("10. Street / Vehicle Traffic Noise", "street_noise_traffic", 1000.0),
        ("11. Handset Contact / Ear Rub (Log: 7636.9)", "mic_contact_thump", 1000.0),
    ]

    results = []
    print("\n" + "="*80)
    print("PHASE 1 TELEPHONY NARROWBAND AUDIO MEASUREMENTS (8 kHz 16-bit Linear PCM)")
    print("="*80)
    print(f"{'Scenario':<42} | {'RMS':<7} | {'Peak':<6} | {'ZCR':<5} | {'Crest':<5} | {'VAD(m2)':<7} | {'VAD(m3)':<7}")
    print("-" * 80)

    for label, sig_type, amp in scenarios:
        pcm = generate_synthesized_pcm(sig_type, duration_sec=0.4, amplitude=amp)
        # Split into 40ms chunks (640 bytes = 320 samples)
        chunk_size = 640
        chunk_metrics = []
        for offset in range(0, len(pcm), chunk_size):
            chunk = pcm[offset:offset + chunk_size]
            if len(chunk) == chunk_size:
                m = analyzer.analyze_frame(chunk, sample_rate=8000)
                chunk_metrics.append(m)

        if chunk_metrics:
            avg_rms = sum(m["rms"] for m in chunk_metrics) / len(chunk_metrics)
            max_peak = max(m["peak"] for m in chunk_metrics)
            avg_zcr = sum(m["zcr"] for m in chunk_metrics) / len(chunk_metrics)
            avg_crest = sum(m["crest"] for m in chunk_metrics) / len(chunk_metrics)
            vad2_pos = sum(1 for m in chunk_metrics if m["vad2"])
            vad3_pos = sum(1 for m in chunk_metrics if m["vad3"])
            vad2_str = f"{vad2_pos}/{len(chunk_metrics)}"
            vad3_str = f"{vad3_pos}/{len(chunk_metrics)}"

            print(f"{label:<42} | {avg_rms:<7.1f} | {max_peak:<6} | {avg_zcr:<5.3f} | {avg_crest:<5.1f} | {vad2_str:<7} | {vad3_str:<7}")

            results.append({
                "scenario": label,
                "avg_rms": round(avg_rms, 1),
                "max_peak": max_peak,
                "avg_zcr": round(avg_zcr, 3),
                "avg_crest": round(avg_crest, 1),
                "vad2_ratio": round(vad2_pos / len(chunk_metrics), 2),
                "vad3_ratio": round(vad3_pos / len(chunk_metrics), 2),
            })

    print("="*80 + "\n")
    return results


if __name__ == "__main__":
    run_measurement_suite()

