"""
Dynamic Persistent TTS Audio Cache for CityLinc Voice Agent.
Saves 60%-80% of Sarvam AI TTS credits by persisting and instantly serving
previously synthesized voice responses from an in-memory LRU cache and disk storage.
"""
import base64
import collections
import hashlib
import json
import logging
import time
import unicodedata
from pathlib import Path
from typing import Dict, Any, Optional, Tuple

logger = logging.getLogger("citylinc.tts_cache")

# Default cache directory: data/tts_cache
DEFAULT_CACHE_DIR = Path(__file__).resolve().parent.parent.parent.parent / "data" / "tts_cache"


class DynamicTTSCache:
    """
    Two-tier (In-Memory LRU + Persistent Disk) Text-to-Speech Cache.
    Provider- and voice-isolated using a versioned namespace so legacy
    provider-ambiguous disk entries are never reused across providers.
    """
    CACHE_KEY_NAMESPACE = "v2"

    def __init__(self, cache_dir: Optional[Path] = None, max_memory_entries: int = 500):
        self.cache_dir = cache_dir or DEFAULT_CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_memory_entries = max_memory_entries

        # In-memory LRU cache: cache_key -> dict(audio_bytes, audio_base64, format, text, provider, voice, model)
        self._memory_cache: collections.OrderedDict[str, Dict[str, Any]] = collections.OrderedDict()

        # Telemetry & Cost Savings Metrics
        self._stats = {
            "hits": 0,
            "misses": 0,
            "saved_characters": 0,
            "saved_api_calls": 0,
            "total_cached_files": 0,
            "last_hit_text": None,
            "last_hit_time": None
        }

        # Initialize existing disk cache index
        self._sync_disk_index()

    def _sync_disk_index(self):
        """Scans disk directory to count pre-existing cached entries."""
        try:
            meta_files = list(self.cache_dir.glob("*.meta.json"))
            self._stats["total_cached_files"] = len(meta_files)
            logger.info(f"Initialized DynamicTTSCache: {len(meta_files)} entries pre-cached on disk at {self.cache_dir}")
        except Exception as e:
            logger.warning(f"Could not scan disk cache directory: {e}")

    def clear(self, memory_only: bool = False):
        """Clears memory and optionally disk cache."""
        self._memory_cache.clear()
        if not memory_only:
            try:
                for f in self.cache_dir.glob("*"):
                    if f.is_file():
                        f.unlink()
                self._stats["total_cached_files"] = 0
            except Exception as e:
                logger.warning(f"Error clearing disk cache: {e}")

    @staticmethod
    def normalize_text(text: str) -> str:
        """Normalizes text for deterministic cache key generation."""
        if not text:
            return ""
        # Unicode Normalization (NFC) and collapse extra whitespace
        norm = unicodedata.normalize("NFC", text.strip())
        return " ".join(norm.split())

    def compute_cache_key(
        self,
        text: str,
        language_code: str = "mr-IN",
        speaker: str = "shubh",
        pace: float = 1.0,
        model: str = "bulbul:v3",
        codec: str = "mp3",
        provider: str = "sarvam",
        voice: Optional[str] = None,
    ) -> str:
        """
        Generates a deterministic versioned SHA-256 hash key isolated by provider,
        actual voice identity, language, pace, model, codec, and normalized text.
        """
        clean_text = self.normalize_text(text)
        pace_str = f"{float(pace):.2f}"
        eff_provider = (provider or "sarvam").strip().lower()
        eff_voice = (voice or speaker or "").strip()
        eff_model = (model or "").strip()
        raw_key = (
            f"{self.CACHE_KEY_NAMESPACE}|{eff_provider}|{eff_voice}|"
            f"{language_code}|{pace_str}|{eff_model}|{codec}|{clean_text}"
        )
        return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    def get(
        self,
        text: str,
        language_code: str = "mr-IN",
        speaker: str = "shubh",
        pace: float = 1.0,
        model: str = "bulbul:v3",
        codec: str = "mp3",
        include_raw_bytes: bool = False,
        provider: str = "sarvam",
        voice: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Retrieves cached audio for the given provider/voice and synthesis parameters.
        Checks In-Memory LRU first (0ms), then falls back to persistent disk.
        Returns None if cache miss or provider/voice metadata mismatch.
        """
        clean_text = self.normalize_text(text)
        if not clean_text:
            return None

        eff_provider = (provider or "sarvam").strip().lower()
        eff_voice = (voice or speaker or "").strip()
        eff_model = (model or "").strip()
        key = self.compute_cache_key(
            clean_text,
            language_code=language_code,
            speaker=speaker,
            pace=pace,
            model=eff_model,
            codec=codec,
            provider=eff_provider,
            voice=eff_voice,
        )

        # 1. Tier 1: Check In-Memory LRU
        if key in self._memory_cache:
            entry = self._memory_cache[key]
            # Move to end (most recently used)
            self._memory_cache.move_to_end(key)
            self._record_hit(clean_text)
            logger.debug(
                "[TTS Cache Hit (RAM)] key=%s provider=%s voice=%s lang=%s chars=%d",
                key[:8],
                eff_provider,
                eff_voice,
                language_code,
                len(clean_text),
            )
            res = {
                "audio_base64": entry["audio_base64"],
                "format": entry["format"],
                "language_code": language_code,
                "provider": entry.get("provider", eff_provider),
                "voice": entry.get("voice", eff_voice),
                "speaker": entry.get("voice", eff_voice),
                "model": entry.get("model", eff_model),
                "is_fallback": entry.get("provider", eff_provider) != "sarvam",
                "cached": True,
                "tier": "memory",
                "cache_key": key,
                "latency_ms": 0.0
            }
            if include_raw_bytes:
                res["audio_bytes"] = entry["audio_bytes"]
            return res

        # 2. Tier 2: Check Persistent Disk Storage
        audio_file = self.cache_dir / f"{key}.{codec}"
        meta_file = self.cache_dir / f"{key}.meta.json"

        if audio_file.exists():
            try:
                meta: Dict[str, Any] = {}
                if meta_file.exists():
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    # Reject legacy or mismatched provider/voice disk entries
                    if meta.get("namespace") != self.CACHE_KEY_NAMESPACE:
                        self._stats["misses"] += 1
                        return None
                    if meta.get("provider") != eff_provider or (meta.get("voice") or meta.get("speaker")) != eff_voice:
                        self._stats["misses"] += 1
                        return None

                audio_bytes = audio_file.read_bytes()
                audio_base64 = base64.b64encode(audio_bytes).decode("ascii")
                fmt = f"audio/{codec}"

                if meta_file.exists():
                    try:
                        meta["hit_count"] = meta.get("hit_count", 0) + 1
                        meta["last_accessed"] = time.time()
                        meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                    except Exception:
                        pass

                # Promote to In-Memory LRU
                self._put_memory(key, {
                    "audio_base64": audio_base64,
                    "audio_bytes": audio_bytes,
                    "format": fmt,
                    "text": clean_text,
                    "provider": eff_provider,
                    "voice": eff_voice,
                    "model": eff_model,
                })

                self._record_hit(clean_text)
                logger.info(
                    "[TTS Cache Hit (Disk)] key=%s provider=%s voice=%s lang=%s chars=%d",
                    key[:8],
                    eff_provider,
                    eff_voice,
                    language_code,
                    len(clean_text),
                )
                res = {
                    "audio_base64": audio_base64,
                    "format": fmt,
                    "language_code": language_code,
                    "provider": eff_provider,
                    "voice": eff_voice,
                    "speaker": eff_voice,
                    "model": eff_model,
                    "is_fallback": eff_provider != "sarvam",
                    "cached": True,
                    "tier": "disk",
                    "cache_key": key,
                    "latency_ms": 0.0
                }
                if include_raw_bytes:
                    res["audio_bytes"] = audio_bytes
                return res
            except Exception as ex:
                logger.warning(f"Failed to read disk cache entry {key}: {ex}")

        # Cache Miss
        self._stats["misses"] += 1
        return None

    def put(
        self,
        text: str,
        language_code: str = "mr-IN",
        speaker: str = "shubh",
        pace: float = 1.0,
        model: str = "bulbul:v3",
        codec: str = "mp3",
        audio_base64: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
        provider: str = "sarvam",
        voice: Optional[str] = None,
    ) -> Optional[str]:
        """
        Stores freshly synthesized audio in both In-Memory LRU and Persistent Disk,
        isolated by provider and actual voice identity.
        """
        clean_text = self.normalize_text(text)
        if not clean_text:
            return None

        # Resolve bytes and base64
        if audio_bytes is None and audio_base64:
            try:
                audio_bytes = base64.b64decode(audio_base64)
            except Exception as e:
                logger.error(f"Cannot decode audio_base64 for cache insertion: {e}")
                return None

        if audio_base64 is None and audio_bytes:
            audio_base64 = base64.b64encode(audio_bytes).decode("ascii")

        if not audio_bytes or len(audio_bytes) < 32:
            return None

        eff_provider = (provider or "sarvam").strip().lower()
        eff_voice = (voice or speaker or "").strip()
        eff_model = (model or "").strip()
        key = self.compute_cache_key(
            clean_text,
            language_code=language_code,
            speaker=speaker,
            pace=pace,
            model=eff_model,
            codec=codec,
            provider=eff_provider,
            voice=eff_voice,
        )
        fmt = f"audio/{codec}"

        # 1. Store in In-Memory LRU
        self._put_memory(key, {
            "audio_base64": audio_base64,
            "audio_bytes": audio_bytes,
            "format": fmt,
            "text": clean_text,
            "provider": eff_provider,
            "voice": eff_voice,
            "model": eff_model,
        })

        # 2. Persist to Disk asynchronously or synchronously
        try:
            audio_file = self.cache_dir / f"{key}.{codec}"
            meta_file = self.cache_dir / f"{key}.meta.json"

            audio_file.write_bytes(audio_bytes)

            meta = {
                "namespace": self.CACHE_KEY_NAMESPACE,
                "key": key,
                "provider": eff_provider,
                "voice": eff_voice,
                "text": clean_text,
                "language_code": language_code,
                "speaker": eff_voice,
                "pace": pace,
                "model": eff_model,
                "codec": codec,
                "created_at": time.time(),
                "hit_count": 0,
                "last_accessed": time.time(),
                "size_bytes": len(audio_bytes)
            }
            meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            self._stats["total_cached_files"] = len(list(self.cache_dir.glob("*.meta.json")))
            logger.debug(
                "[TTS Cache Stored] key=%s provider=%s voice=%s chars=%d bytes=%d",
                key[:8],
                eff_provider,
                eff_voice,
                len(clean_text),
                len(audio_bytes),
            )
        except Exception as ex:
            logger.error(f"Failed to persist TTS cache to disk: {ex}")

        return key

    def _put_memory(self, key: str, data: Dict[str, Any]):
        """Adds to in-memory OrderedDict, enforcing max capacity."""
        if key in self._memory_cache:
            self._memory_cache.move_to_end(key)
        self._memory_cache[key] = data

        if len(self._memory_cache) > self.max_memory_entries:
            # Evict oldest
            evicted_key, _ = self._memory_cache.popitem(last=False)
            logger.debug(f"Evicted oldest TTS cache entry from RAM: {evicted_key[:8]}")

    def _record_hit(self, text: str):
        """Records hit telemetry and character savings."""
        self._stats["hits"] += 1
        self._stats["saved_api_calls"] += 1
        self._stats["saved_characters"] += len(text)
        self._stats["last_hit_text"] = text[:60]
        self._stats["last_hit_time"] = time.time()

    def get_stats(self) -> Dict[str, Any]:
        """Returns cache telemetry and estimated cost savings."""
        hits = self._stats["hits"]
        misses = self._stats["misses"]
        total_queries = hits + misses
        hit_ratio = round((hits / total_queries * 100), 1) if total_queries > 0 else 0.0

        # Estimated INR saved: Sarvam pricing ~₹15-20 per 10,000 characters
        chars_saved = self._stats["saved_characters"]
        est_savings_inr = round((chars_saved / 10000.0) * 18.0, 2)

        return {
            "hits": hits,
            "misses": misses,
            "total_queries": total_queries,
            "hit_ratio_percent": hit_ratio,
            "saved_characters": chars_saved,
            "saved_api_calls": self._stats["saved_api_calls"],
            "estimated_savings_inr": est_savings_inr,
            "memory_entries": len(self._memory_cache),
            "disk_entries": self._stats["total_cached_files"],
            "cache_dir": str(self.cache_dir),
            "last_hit_text": self._stats["last_hit_text"]
        }

    def clear_memory(self):
        """Clears in-memory cache (disk remains intact)."""
        self._memory_cache.clear()


# Global Singleton Instance
dynamic_tts_cache = DynamicTTSCache()
