from __future__ import annotations
"""
WebRTC Media Processing Pipeline for CityLinc Voice Agent.
Handles incoming Opus media tracks, PyAV resampling (48kHz -> 16kHz PCM),
server-side silence VAD, and outgoing 20ms frame clock with barge-in queue purging.
"""
import asyncio
import collections
import fractions
import io
import logging
import math
import struct
import time
import wave
from typing import Callable, Optional, List, Deque
try:
    import av
    from aiortc import MediaStreamTrack, AudioStreamTrack
    HAS_WEBRTC_MEDIA = True
except ImportError:
    HAS_WEBRTC_MEDIA = False
    class _MockAudioFrame:
        def __init__(self, *args, **kwargs):
            self.samples = 960
            self.pts = 0
            self.time_base = fractions.Fraction(1, 48000)
    class _MockAudioResampler:
        def __init__(self, *args, **kwargs):
            pass
        def resample(self, *args, **kwargs):
            return []
    class _MockAv:
        AudioFrame = _MockAudioFrame
        AudioResampler = _MockAudioResampler
        def open(self, *args, **kwargs):
            raise RuntimeError("PyAV/aiortc is not installed. WebRTC media processing unavailable.")
    av = _MockAv()
    class MediaStreamTrack:
        kind = "audio"
    class AudioStreamTrack(MediaStreamTrack):
        pass

logger = logging.getLogger("citylinc.webrtc.media")

def calculate_pcm16_rms(pcm_bytes: bytes) -> float:
    """Calculates RMS energy of 16-bit signed integer mono PCM bytes."""
    count = len(pcm_bytes) // 2
    if count == 0:
        return 0.0
    try:
        format_str = f"<{count}h"
        shorts = struct.unpack(format_str, pcm_bytes)
        sum_sq = sum(s * s for s in shorts)
        return math.sqrt(sum_sq / count)
    except Exception as e:
        logger.debug(f"RMS calculation error: {e}")
        return 0.0

def create_wav_bytes(pcm_16k_mono: bytes) -> bytes:
    """Wraps raw 16kHz 16-bit mono PCM into a standard WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16000)
        wav_file.writeframes(pcm_16k_mono)
    return buf.getvalue()


class CityLincAudioTrack(AudioStreamTrack):
    """
    Outbound WebRTC Audio Track.
    Paces audio frames at exact 20ms intervals (48,000 Hz, 960 samples per frame).
    Provides instant queue flushing on barge-in and comfort noise/silence generation when idle.
    """
    kind = "audio"

    def __init__(self, sample_rate: int = 48000):
        super().__init__()
        self.sample_rate = sample_rate
        self.samples_per_frame = int(sample_rate * 0.02)  # 960 samples for 20ms @ 48kHz
        self._queue: asyncio.Queue[Optional[av.AudioFrame]] = asyncio.Queue()
        self._timestamp = 0
        self._time_base = fractions.Fraction(1, self.sample_rate)
        self._silence_pcm = bytes(self.samples_per_frame * 2)  # 16-bit signed zeros
        self._is_active = True
        self._active_utterance_id: Optional[str] = None
        self._last_enqueued_at: float = 0.0

    @property
    def active_utterance_id(self) -> Optional[str]:
        return self._active_utterance_id

    @property
    def is_playing(self) -> bool:
        """Returns True if there are active audio frames in the queue."""
        return not self._queue.empty()

    @property
    def queued_duration_seconds(self) -> float:
        """Returns remaining queued audio duration in seconds."""
        return self._queue.qsize() * 0.02

    def is_queue_empty(self) -> bool:
        return self._queue.empty()

    def in_grace_period(self, grace_seconds: float = 1.2) -> bool:
        """Returns True if audio frames were enqueued within the grace period."""
        if self._last_enqueued_at <= 0.0:
            return False
        return (time.time() - self._last_enqueued_at) < grace_seconds

    async def recv(self) -> av.AudioFrame:
        """
        WebRTC engine calls recv() every 20ms.
        Yields enqueued speech frame or silence frame with monotonic timestamp.
        """
        frame: Optional[av.AudioFrame] = None
        try:
            # Check if an audio frame is available without blocking indefinitely
            frame = self._queue.get_nowait()
        except asyncio.QueueEmpty:
            frame = None

        if frame is None:
            # Generate 20ms silence frame (comfort noise / DTX)
            frame = av.AudioFrame(format="s16", layout="mono", samples=self.samples_per_frame)
            frame.planes[0].update(self._silence_pcm)
            frame.sample_rate = self.sample_rate
            frame.time_base = self._time_base

        frame.pts = self._timestamp
        frame.time_base = self._time_base
        frame.sample_rate = self.sample_rate
        self._timestamp += self.samples_per_frame
        return frame

    def flush(self, force: bool = True) -> int:
        """
        Instant Barge-In Flush.
        Purges all pending audio frames from the queue within microseconds.
        If in initial grace period (< 1.2s from enqueue) and not forced, ignores flush to prevent self-barge-in from speaker echo.
        """
        if not force and self.in_grace_period(1.2):
            logger.info("CityLincAudioTrack: Preserving audio queue, inside 1.2s acoustic echo grace period.")
            return 0

        discarded = 0
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
                discarded += 1
            except asyncio.QueueEmpty:
                break
        self._active_utterance_id = None
        if discarded > 0:
            logger.info(f"CityLincAudioTrack flushed {discarded} pending frames ({discarded * 20}ms) on barge-in.")
        return discarded

    async def enqueue_audio_bytes(self, audio_bytes: bytes, utterance_id: Optional[str] = None):
        """
        Decodes incoming audio (WAV, MP3, etc.), resamples to 48kHz mono s16,
        slices into exact 960-sample frames, and enqueues them.
        """
        if not audio_bytes or len(audio_bytes) < 44:
            return

        self._active_utterance_id = utterance_id
        current_utterance = utterance_id

        def _decode_and_resample() -> List[av.AudioFrame]:
            frames_to_send = []
            try:
                container = av.open(io.BytesIO(audio_bytes))
                resampler = av.AudioResampler(
                    format="s16",
                    layout="mono",
                    rate=self.sample_rate
                )

                pcm_accumulator = bytearray()
                bytes_per_frame = self.samples_per_frame * 2  # 16-bit = 2 bytes per sample

                for stream in container.streams.audio:
                    for packet in container.demux(stream):
                        for frame in packet.decode():
                            for resampled in resampler.resample(frame):
                                pcm_accumulator.extend(bytes(resampled.planes[0]))
                                while len(pcm_accumulator) >= bytes_per_frame:
                                    chunk = bytes(pcm_accumulator[:bytes_per_frame])
                                    del pcm_accumulator[:bytes_per_frame]

                                    out_frame = av.AudioFrame(
                                        format="s16",
                                        layout="mono",
                                        samples=self.samples_per_frame
                                    )
                                    out_frame.planes[0].update(chunk)
                                    out_frame.sample_rate = self.sample_rate
                                    out_frame.time_base = self._time_base
                                    frames_to_send.append(out_frame)

                # Send remaining samples with zero-padding if any
                if len(pcm_accumulator) > 0:
                    padding = bytes_per_frame - len(pcm_accumulator)
                    chunk = bytes(pcm_accumulator) + bytes(padding)
                    out_frame = av.AudioFrame(
                        format="s16",
                        layout="mono",
                        samples=self.samples_per_frame
                    )
                    out_frame.planes[0].update(chunk)
                    out_frame.sample_rate = self.sample_rate
                    out_frame.time_base = self._time_base
                    frames_to_send.append(out_frame)

            except Exception as ex:
                logger.error(f"Error decoding audio for WebRTC outbound track: {ex}", exc_info=True)
            return frames_to_send

        # Perform CPU decoding/resampling in thread pool to prevent event loop lag
        frames = await asyncio.to_thread(_decode_and_resample)

        # Enqueue frames only if utterance hasn't been cancelled by barge-in in the meantime
        if self._active_utterance_id == current_utterance or current_utterance is None:
            for f in frames:
                if self._active_utterance_id != current_utterance and current_utterance is not None:
                    break  # Dropped midway due to barge-in
                await self._queue.put(f)
            self._last_enqueued_at = time.time()
            logger.info(f"Enqueued {len(frames)} frames ({len(frames)*20}ms audio) for utterance {current_utterance}")

    def close(self):
        """Stops track and cleans up."""
        self._is_active = False
        self.flush()


class InboundAudioReceiver:
    """
    Listens to incoming browser microphone track (MediaStreamTrack),
    resamples Opus frames to 16kHz mono PCM, applies energy-based VAD with pre-roll protection,
    triggers barge-in upon speech detection, and packages complete utterances as WAV.
    """

    def __init__(
        self,
        track: MediaStreamTrack,
        on_speech_started: Optional[Callable[[], None]] = None,
        on_utterance_complete: Optional[Callable[[bytes], asyncio.Future]] = None,
        speech_energy_threshold: float = 240.0,
        silence_duration_ms: int = 750,
        min_speech_duration_ms: int = 80,
        preroll_duration_ms: int = 350,
        max_utterance_seconds: float = 14.0
    ):
        self.track = track
        self.on_speech_started = on_speech_started
        self.on_utterance_complete = on_utterance_complete
        self.speech_energy_threshold = speech_energy_threshold
        self.silence_frames_needed = max(5, int(silence_duration_ms / 20))
        self.min_speech_frames = max(2, int(min_speech_duration_ms / 20))
        self.max_frames = int(max_utterance_seconds * 50)
        self.preroll_frames = max(5, int(preroll_duration_ms / 20))

        self.resampler = av.AudioResampler(
            format="s16",
            layout="mono",
            rate=16000
        )

        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._pcm_buffer = bytearray()
        self._preroll_buffer: Deque[bytes] = collections.deque(maxlen=self.preroll_frames)
        self._candidate_speech_frames: List[bytes] = []
        self._is_speaking = False
        self._speech_frame_count = 0
        self._silence_frame_count = 0

    def start(self) -> asyncio.Task:
        """Starts background consumption of incoming WebRTC audio frames."""
        self._running = True
        self._task = asyncio.create_task(self._read_loop())
        return self._task

    async def stop(self):
        """Stops audio receiver loop gracefully."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _read_loop(self):
        """Continuous frame reading loop."""
        logger.info("Inbound WebRTC audio receiver loop started.")
        pcm_accumulator = bytearray()
        bytes_per_16k_frame = 320 * 2  # 20ms @ 16kHz mono 16-bit = 640 bytes

        try:
            while self._running:
                try:
                    frame = await self.track.recv()
                except Exception as ex:
                    logger.debug(f"Inbound track recv ended or errored: {ex}")
                    break

                # Resample incoming frame to 16kHz mono s16
                resampled_frames = self.resampler.resample(frame)
                for rf in resampled_frames:
                    pcm_accumulator.extend(bytes(rf.planes[0]))

                # Process all 20ms (640-byte) blocks
                while len(pcm_accumulator) >= bytes_per_16k_frame:
                    chunk = bytes(pcm_accumulator[:bytes_per_16k_frame])
                    del pcm_accumulator[:bytes_per_16k_frame]
                    await self._process_20ms_chunk(chunk)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error in inbound WebRTC read loop: {e}", exc_info=True)
        finally:
            logger.info("Inbound WebRTC audio receiver loop stopped.")

    async def _process_20ms_chunk(self, chunk: bytes):
        """VAD State Machine processing for each 20ms chunk of 16kHz PCM with pre-roll protection."""
        rms = calculate_pcm16_rms(chunk)
        is_speech_frame = rms > self.speech_energy_threshold

        if not self._is_speaking:
            if is_speech_frame:
                self._speech_frame_count += 1
                self._candidate_speech_frames.append(chunk)

                if self._speech_frame_count >= self.min_speech_frames:
                    # Speech onset verified!
                    self._is_speaking = True
                    preroll_count = len(self._preroll_buffer)
                    candidate_count = len(self._candidate_speech_frames)
                    logger.info(
                        f"WebRTC VAD: User started speaking (RMS: {rms:.1f} > {self.speech_energy_threshold}). "
                        f"Pre-pending {preroll_count} pre-roll frames ({preroll_count*20}ms) + {candidate_count} onset frames."
                    )
                    # 1. Prepend all pre-roll frames so soft initial consonants ('h', 's', 'k', etc.) are never cut off
                    for pre in self._preroll_buffer:
                        self._pcm_buffer.extend(pre)
                    self._preroll_buffer.clear()

                    # 2. Add all candidate speech frames collected during onset confirmation
                    for cand in self._candidate_speech_frames:
                        self._pcm_buffer.extend(cand)
                    self._candidate_speech_frames.clear()

                    if self.on_speech_started:
                        try:
                            res = self.on_speech_started()
                            if asyncio.iscoroutine(res):
                                await res
                        except Exception as ex:
                            logger.error(f"Error in on_speech_started callback: {ex}")
            else:
                # Silence while not speaking: maintain rolling pre-roll buffer
                self._speech_frame_count = 0
                self._candidate_speech_frames.clear()
                self._preroll_buffer.append(chunk)

        else:
            # We are actively recording speech!
            self._pcm_buffer.extend(chunk)

            if is_speech_frame:
                self._silence_frame_count = 0
            else:
                self._silence_frame_count += 1
                total_frames = len(self._pcm_buffer) // 640

                # Check if silence hangover reached or max utterance length reached
                if self._silence_frame_count >= self.silence_frames_needed or total_frames >= self.max_frames:
                    logger.info(
                        f"WebRTC VAD: Utterance completed (total duration: {total_frames * 20}ms, "
                        f"silence frames: {self._silence_frame_count})."
                    )

                    # Trim trailing dead-air to at most 10 frames (200ms) for cleaner STT
                    trailing_silence_bytes = self._silence_frame_count * 640
                    keep_silence_bytes = min(10 * 640, trailing_silence_bytes)
                    bytes_to_trim = max(0, trailing_silence_bytes - keep_silence_bytes)

                    if bytes_to_trim > 0 and len(self._pcm_buffer) > bytes_to_trim:
                        completed_pcm = bytes(self._pcm_buffer[:-bytes_to_trim])
                    else:
                        completed_pcm = bytes(self._pcm_buffer)

                    self._pcm_buffer.clear()
                    self._is_speaking = False
                    self._speech_frame_count = 0
                    self._silence_frame_count = 0
                    self._candidate_speech_frames.clear()
                    self._preroll_buffer.clear()

                    # Minimum length check (at least 3 frames of actual sound)
                    if self.on_utterance_complete and len(completed_pcm) >= 640 * 3:
                        avg_rms = calculate_pcm16_rms(completed_pcm)
                        if avg_rms >= self.speech_energy_threshold * 0.60:
                            wav_bytes = create_wav_bytes(completed_pcm)
                            try:
                                res = self.on_utterance_complete(wav_bytes)
                                if asyncio.iscoroutine(res):
                                    await res
                            except Exception as ex:
                                logger.error(f"Error in on_utterance_complete callback: {ex}")
                        else:
                            logger.info(f"WebRTC VAD: Discarded low-energy ambient sound (avg RMS: {avg_rms:.1f} < {self.speech_energy_threshold * 0.60:.1f})")
                    else:
                        logger.info(f"WebRTC VAD: Discarded micro noise burst (frames: {len(completed_pcm)//640})")
