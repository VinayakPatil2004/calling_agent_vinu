"""
CityLinc Conversation Context Engine.
Tracks multi-turn conversational session state, user intent, resolved origins/destinations,
current user location, selected routes, timetable results, and handles natural follow-up queries.

Phase 4.1 Upgrades:
- Distinguishes Marathi 'पासून'/'पासुन' (from) from standalone 'पास' (bus pass).
- English syntax support for 'reach [Dest] from [Orig]', 'get to [Dest] from [Orig]', etc.
- Four distinct hospital intents: HOSPITAL_COUNT, NEARBY_HOSPITAL, HOSPITAL_NAVIGATION, HOSPITAL_DISTANCE.
- Multi-turn current location tracking ('मी KBT Circle जवळ आहे', 'I am at CBS').
- Follow-up query resolution reusing structured context.
- Strict session isolation and graceful error recovery.
"""
import re
import os
import time
import json
import unicodedata
import uuid
import logging
import threading
from contextlib import contextmanager
from collections.abc import MutableMapping
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Any, Tuple, Callable
from pydantic import BaseModel, ConfigDict, Field

from backend.app.core.config import settings

from backend.app.services.route_engine import route_engine, JourneySearchResult, DirectRouteOption, parse_natural_departure_time
from backend.app.services.timetable_engine import timetable_engine, TimetableResponse
from backend.app.services.location_service import location_service
from backend.app.services.citylinc_knowledge import knowledge_service, LOCATION_ALIASES, DEVANAGARI_DIGITS
from backend.app.services.number_formatter import format_text_for_speech
from backend.app.services.fare_service import fare_service
from backend.app.services.stops_registry import stops_registry
from backend.app.services.citylinc_knowledge import normalize_stt_phonetics

logger = logging.getLogger("citylinc.context")

# Explicit conversation termination phrases
TERMINATION_PATTERNS = [
    r'\b(?:goodbye|bye|bye\s*bye|see\s*you|exit|quit|stop\s+conversation|end\s+(?:the\s+)?call|hang\s*up|cut\s*the\s*call)\b',
    r'^\s*call\s*cut\s*$',
    r'(?<![\u0900-\u097F])(?:बाय|बाय\s*बाय|अलविदा|टाटा|थोड्या\s*वेळाने\s*बोलू)(?![\u0900-\u097F])',
    r'(?<![\u0900-\u097F])(?:मला\s*(?:आता|सध्या)?\s*(?:मदत|काही)?\s*नको|आता\s*नको|काही\s*नको|काही\s*नाही|काही\s*मदत\s*नको)(?![\u0900-\u097F])',
    r'(?<![\u0900-\u097F])(?:मला\s*(?:आता|सध्या|पुढे)?\s*बोलायच[ेयं]\s*नाही|आता\s*बोलायच[ेयं]\s*नाही|बोलणं\s*(?:झालं|बंद))(?![\u0900-\u097F])',
    r'(?<![\u0900-\u097F])(?:बस\s*आता\s*काही\s*नको|बस\s*एवढंच|एवढंच\s*हवं\s*होतं|एवढीच\s*माहिती|बस\s*इतना\s*ही)(?![\u0900-\u097F])',
    r'(?<![\u0900-\u097F])(?:मुझे\s*(?:अब|और)?\s*मदद\s*नहीं\s*चाहिए|मुझे\s*(?:अब\s*)?बात\s*नहीं\s*करनी|अब\s*बात\s*नहीं\s*करनी|बस\s*(?:अब\s*)?बंद\s*(?:कर\s*देंगे|कर\s*दो|करो|कीजिए|करना\s*है))(?![\u0900-\u097F])',
    r'(?<![\u0900-\u097F])(?:बंद\s*कर\s*देंगे|बंद\s*कर\s*दो|बंद\s*करो|कॉल\s*काट\s*दो|कॉल\s*रख\s*दो)(?![\u0900-\u097F])',
    r'(?<![\u0900-\u097F])(?:कॉल\s*बंद\s*करा|कॉल\s*कट\s*करा|फोन\s*ठेवा|थांबवा|बस\s*बंद\s*करा)(?![\u0900-\u097F])',
    r'(?<![\u0900-\u097F])(?:ठेवू|ठेवू\s*का|ठेवतो|ठेवते|ठेवतो\s*मी|ठेवू\s*मी|फोन\s*ठेवू|फोन\s*ठेवतो|फोन\s*ठेवा|कॉल\s*ठेवू|कॉल\s*ठेवतो)(?![\u0900-\u097F])',
    r'(?<![\u0900-\u097F])(?:(?:फोन|कॉल)\s*कट\s*(?:करा|करू|करतो|करते|करना|कर\s*दो|करो|कीजिए)|कट\s*(?:करा|कर\s*दो|करो|कीजिए))(?![\u0900-\u097F])',
    r'^\s*(?:फोन|कॉल)\s*कट\s*$',
    r'(?:^\s*(?:झाले|झालं|झाला)\s*[\.\!।]?\s*$|(?<![\u0900-\u097F])(?:काम\s*झाले|काम\s*झालं|झालं\s*माझं|काम\s*पूर्ण\s*झाले)(?![\u0900-\u097F]))',
    r'^\s*(?:हा\s*जी\s*बस|बस\s*आता|बस\s*दादा|बस\s*भाऊ|बस\s*सर)\s*[\.\!।]?\s*$',
    r'(?<![\u0900-\u097F])(?:नाही\s*(?:धन्यवाद|थँक्यू|काही\s*नको))(?![\u0900-\u097F])',
    r'(?<![\u0900-\u097F])(?:ओके|ठीक\s*आहे|चला|हो)\s*(?:बाय|टाटा|अलविदा)(?![\u0900-\u097F])',
    r'(?<![\u0900-\u097F])(?:धन्यवाद|थँक्यू|थैंक\s*यू)\s*(?:बाय|अलविदा|टाटा)(?![\u0900-\u097F])'
]

# Polite acknowledgement phrases (MUST NOT terminate session)
POLITE_THANKS_PATTERNS = [
    r'\b(?:thank\s*you|thanks|thankyou|thx)\b',
    r'(?<![\u0900-\u097F])(?:धन्यवाद|आभार|थँक्यू|थॅंक\s*यु|थैंक\s*यू|थैंक्यू|थँक\s*यू|शुक्रिया|मेहरबानी)(?![\u0900-\u097F])'
]


class BookingDraftState(BaseModel):
    """Serializable per-session pass booking draft persisted inside SessionTransitContext."""

    state: str = "IDLE"
    pass_category: Optional[str] = None
    center_id: Optional[str] = None
    center_code: Optional[str] = None
    center_name: Optional[str] = None
    slot_date: Optional[str] = None
    slot_id: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    offered_slots: List[Dict[str, Any]] = Field(default_factory=list)
    alternative_offer: Optional[Dict[str, Any]] = None
    applicant_name: Optional[str] = None
    attempt_id: Optional[str] = None
    hold_booking_id: Optional[str] = None
    confirmed_booking_id: Optional[str] = None
    confirmed_booking_ref: Optional[str] = None
    last_error_code: Optional[str] = None
    updated_at: float = Field(default_factory=time.time)

    model_config = ConfigDict(extra="ignore")


class SessionTransitContext(BaseModel):
    session_id: str
    language: str = "mr-IN"
    caller_phone: Optional[str] = None
    language_locked: bool = False
    awaiting_language_selection: bool = True
    origin: Optional[str] = None
    destination: Optional[str] = None
    origin_display: Optional[str] = None
    destination_display: Optional[str] = None
    current_location: Optional[str] = None
    current_location_display: Optional[str] = None
    current_location_station_ids: List[int] = []
    current_location_lat: Optional[float] = None
    current_location_lon: Optional[float] = None
    selected_route_id: Optional[int] = None
    selected_rno: Optional[str] = None
    selected_route_name: Optional[str] = None
    selected_hospital_id: Optional[str] = None
    selected_hospital_name: Optional[str] = None
    boarding_stop_id: Optional[int] = None
    boarding_stop_name: Optional[str] = None
    alighting_stop_id: Optional[int] = None
    alighting_stop_name: Optional[str] = None
    last_direct_routes: List[Dict[str, Any]] = []
    last_transfer_routes: List[Dict[str, Any]] = []
    last_fare_estimate: Optional[Dict[str, Any]] = None
    last_timetable_response: Optional[Dict[str, Any]] = None
    pronounce_numbers_in_words: bool = True
    route_search_completed: bool = False
    pronounce_numbers_lang: Optional[str] = None
    last_intent: str = "general"
    last_relevant_intent: str = "general"
    pending_clarification: Optional[str] = None
    pending_complaint_bus: bool = False
    last_response_text: Optional[str] = None
    recent_turns: List[Dict[str, Any]] = Field(default_factory=list)
    is_terminated: bool = False
    turn_count: int = 0
    created_at: float = Field(default_factory=time.time)
    last_active: float = Field(default_factory=time.time)
    version: int = 1
    metadata: Dict[str, Any] = Field(default_factory=dict)
    active_policy_category: Optional[str] = None
    active_domain_entities: List[str] = Field(default_factory=list)
    consecutive_ack_count: int = 0
    booking_draft: Optional[BookingDraftState] = None

    def inherit_from(self, source: "SessionTransitContext", preserve_journey: bool = True) -> "SessionTransitContext":
        """
        Inherits structured state from a parent or prior session context.
        Ensures state continuity across multi-turn queries and reconnected calls.
        """
        if preserve_journey:
            self.origin = source.origin
            self.destination = source.destination
            self.origin_display = source.origin_display
            self.destination_display = source.destination_display
            self.current_location = source.current_location
            self.current_location_display = source.current_location_display
            self.current_location_station_ids = list(source.current_location_station_ids)
            self.current_location_lat = source.current_location_lat
            self.current_location_lon = source.current_location_lon
            self.selected_route_id = source.selected_route_id
            self.selected_rno = source.selected_rno
            self.selected_route_name = source.selected_route_name
            self.selected_hospital_id = source.selected_hospital_id
            self.selected_hospital_name = source.selected_hospital_name
            self.boarding_stop_id = source.boarding_stop_id
            self.boarding_stop_name = source.boarding_stop_name
            self.alighting_stop_id = source.alighting_stop_id
            self.alighting_stop_name = source.alighting_stop_name
            self.last_direct_routes = [dict(r) for r in source.last_direct_routes]
            self.last_transfer_routes = [dict(r) for r in source.last_transfer_routes]
            self.last_fare_estimate = dict(source.last_fare_estimate) if source.last_fare_estimate else None
            self.last_timetable_response = dict(source.last_timetable_response) if source.last_timetable_response else None
            self.route_search_completed = source.route_search_completed

        self.language = source.language
        self.language_locked = source.language_locked
        self.awaiting_language_selection = False
        self.pronounce_numbers_in_words = source.pronounce_numbers_in_words
        self.pronounce_numbers_lang = source.pronounce_numbers_lang
        self.last_intent = source.last_intent
        self.last_relevant_intent = source.last_relevant_intent
        self.pending_complaint_bus = source.pending_complaint_bus
        self.recent_turns = [
            dict(t)
            for t in source.recent_turns
            if isinstance(t, dict)
            and t.get("response_source") != "pending_llm"
            and not t.get("is_placeholder")
            and str(t.get("response_text") or "").strip()
        ]
        self.active_policy_category = source.active_policy_category
        self.active_domain_entities = list(source.active_domain_entities)
        if source.caller_phone and not self.caller_phone:
            self.caller_phone = source.caller_phone
        self.last_active = time.time()
        self.version += 1
        return self


def _redact_redis_url(redis_url: str) -> str:
    """Masks embedded password credentials in Redis URLs before logging or health reporting."""
    raw = (redis_url or "").strip()
    if not raw or "@" not in raw:
        return raw
    try:
        from urllib.parse import urlsplit
        parsed = urlsplit(raw)
        if parsed.password is not None:
            host = parsed.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            port = f":{parsed.port}" if parsed.port else ""
            user_part = f"{parsed.username}:***" if parsed.username else ":***"
            return f"{parsed.scheme}://{user_part}@{host}{port}{parsed.path or ''}"
    except Exception:
        pass
    return "<redacted-redis-url>"


class RedisConnectionManager:
    """
    Manages robust connection pooling, exponential backoff reconnects,
    and degraded-state tracking for Redis cluster shared memory.
    """
    def __init__(
        self,
        redis_url: str = "",
        max_connections: int = 50,
        socket_timeout: float = 2.0,
        socket_connect_timeout: float = 2.0,
        health_check_interval: int = 30,
        backoff_base: float = 0.2,
        backoff_max: float = 10.0,
        backoff_factor: float = 2.0
    ):
        self.redis_url = redis_url
        self.max_connections = max_connections
        self.socket_timeout = socket_timeout
        self.socket_connect_timeout = socket_connect_timeout
        self.health_check_interval = health_check_interval
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.backoff_factor = backoff_factor

        self.pool: Optional[Any] = None
        self.client: Optional[Any] = None
        self.is_configured: bool = bool(redis_url)
        self.is_available: bool = False
        self.is_degraded: bool = False
        self.last_error: Optional[str] = None
        self.degraded_since: Optional[float] = None
        self.consecutive_failures: int = 0
        self.total_operations: int = 0
        self.failed_operations: int = 0
        self.last_attempt_time: float = 0.0
        self.current_backoff: float = backoff_base
        self._lock = threading.RLock()

        if self.redis_url:
            self.connect(self.redis_url)

    def connect(self, redis_url: str) -> bool:
        with self._lock:
            self.redis_url = redis_url
            self.is_configured = bool(redis_url)
            if not self.is_configured:
                self.pool = None
                self.client = None
                self.is_available = False
                self.is_degraded = False
                self.last_error = None
                self.degraded_since = None
                self.consecutive_failures = 0
                return False

            try:
                import redis
                self.pool = redis.ConnectionPool.from_url(
                    self.redis_url,
                    max_connections=self.max_connections,
                    socket_timeout=self.socket_timeout,
                    socket_connect_timeout=self.socket_connect_timeout,
                    retry_on_timeout=True,
                    health_check_interval=self.health_check_interval,
                    decode_responses=True
                )
                self.client = redis.Redis(connection_pool=self.pool)
                self.client.ping()
                self.is_available = True
                self.is_degraded = False
                self.last_error = None
                self.degraded_since = None
                self.consecutive_failures = 0
                self.current_backoff = self.backoff_base
                logger.info(
                    f"[RedisConnManager] Connected to Redis pool (max_connections={self.max_connections}) at {_redact_redis_url(self.redis_url)}"
                )
                return True
            except Exception as ex:
                self.last_error = str(ex)
                self.is_available = False
                self.is_degraded = True
                self.degraded_since = time.time()
                self.consecutive_failures += 1
                self.last_attempt_time = time.time()
                from backend.app.core.metrics import runtime_metrics
                runtime_metrics.inc_redis_connection_error()
                logger.warning(f"[RedisConnManager] Initial Redis connection failed ({ex}). Cluster state DEGRADED.")
                return False

    def get_client(self) -> Optional[Any]:
        """
        Returns active Redis client if healthy or ready to retry backoff.
        Implements exponential backoff to avoid hammering a dead Redis.
        """
        with self._lock:
            if not self.is_configured:
                return None

            now = time.time()
            if self.is_degraded:
                # Check if backoff window has elapsed to probe reconnection
                if now - self.last_attempt_time >= self.current_backoff:
                    self.last_attempt_time = now
                    try:
                        if self.client is not None:
                            self.client.ping()
                            self.is_available = True
                            self.is_degraded = False
                            self.degraded_since = None
                            self.consecutive_failures = 0
                            self.current_backoff = self.backoff_base
                            logger.info(
                                f"[RedisConnManager] Redis connection restored at {_redact_redis_url(self.redis_url)}. Degraded state CLEARED."
                            )
                            return self.client
                    except Exception as ex:
                        self.consecutive_failures += 1
                        self.last_error = str(ex)
                        self.current_backoff = min(self.current_backoff * self.backoff_factor, self.backoff_max)
                        from backend.app.core.metrics import runtime_metrics
                        runtime_metrics.inc_redis_connection_error()
                        logger.debug(f"[RedisConnManager] Redis probe failed ({ex}). Next retry in {self.current_backoff:.1f}s")
                return None

            return self.client

    def record_failure(self, error: Exception) -> None:
        from backend.app.core.metrics import runtime_metrics

        runtime_metrics.inc_redis_connection_error()
        with self._lock:
            self.failed_operations += 1
            self.total_operations += 1
            self.consecutive_failures += 1
            self.last_error = str(error)
            if not self.is_degraded:
                self.is_degraded = True
                self.degraded_since = time.time()
                self.last_attempt_time = time.time()
                self.current_backoff = self.backoff_base
                logger.warning(f"[RedisConnManager] Redis failure observed ({error}). Transitioning to DEGRADED mode.")

    def record_success(self) -> None:
        with self._lock:
            self.total_operations += 1
            if self.is_degraded:
                self.is_degraded = False
                self.degraded_since = None
                self.consecutive_failures = 0
                self.current_backoff = self.backoff_base
                logger.info("[RedisConnManager] Redis operation succeeded. Degraded state CLEARED.")

    def get_pool_stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "max_connections": self.max_connections,
                "is_configured": self.is_configured,
                "is_available": self.is_available,
                "is_degraded": self.is_degraded,
                "degraded_since": self.degraded_since,
                "consecutive_failures": self.consecutive_failures,
                "current_backoff_seconds": self.current_backoff,
                "total_operations": self.total_operations,
                "failed_operations": self.failed_operations
            }


class RedisStateMapping(MutableMapping):
    """
    Thread-safe, process-isolated dictionary-like mapping with transparent Redis synchronization.
    Supports local in-memory fallback when Redis is absent or offline, unless operating inside
    an active configured-Redis SessionDistributedLock where commits must remain fail-closed.
    """
    _LUA_COMMIT_WITH_LOCK = """
    if redis.call('get', KEYS[1]) == ARGV[1] then
        redis.call('setex', KEYS[2], tonumber(ARGV[2]), ARGV[3])
        return 1
    else
        return 0
    end
    """
    _LUA_DELETE_WITH_LOCK = """
    if redis.call('get', KEYS[1]) == ARGV[1] then
        redis.call('del', KEYS[2])
        return 1
    else
        return 0
    end
    """

    def __init__(
        self,
        prefix: str,
        ttl_seconds: int = 1800,
        model_cls: type = SessionTransitContext,
        conn_manager: Optional[RedisConnectionManager] = None,
        enforce_active_lock: bool = True,
    ):
        self.prefix = prefix
        self.ttl = int(ttl_seconds)
        self.model_cls = model_cls
        self.conn_manager = conn_manager
        self.enforce_active_lock = enforce_active_lock
        self._local: Dict[str, Any] = {}
        self._lock = threading.RLock()

    def _get_active_configured_lock(self, key: str) -> Optional["SessionDistributedLock"]:
        """Returns the current thread's active configured-Redis lock if enforcing fail-closed writes."""
        if not self.enforce_active_lock:
            return None
        active_lock = _get_active_session_lock(self.conn_manager, key)
        if active_lock is not None:
            active_lock.ensure_ownership()
            if active_lock._is_redis_configured():
                return active_lock
        return None

    def _redis_key(self, key: str) -> str:
        return f"{self.prefix}{key}"

    def _get_redis(self) -> Optional[Any]:
        if self.conn_manager:
            return self.conn_manager.get_client()
        return None

    def is_cluster_replicated(self, key: str) -> bool:
        """Returns True if the key is safely stored and accessible in shared Redis."""
        with self._lock:
            r = self._get_redis()
            if r is not None:
                try:
                    exists = bool(r.exists(self._redis_key(key)))
                    if exists and self.conn_manager:
                        self.conn_manager.record_success()
                    return exists
                except Exception as ex:
                    if self.conn_manager:
                        self.conn_manager.record_failure(ex)
            return False

    def __getitem__(self, key: str) -> Any:
        with self._lock:
            # Check local first for manual aging or test overrides
            if key in self._local:
                local_obj = self._local[key]
                # If locally aged beyond TTL, keep local object so expiry checks function
                if getattr(local_obj, "last_active", 0) < time.time() - self.ttl:
                    return local_obj

                r = self._get_redis()
                if r is not None:
                    try:
                        raw = r.get(self._redis_key(key))
                        if raw is None:
                            # Authoritative deletion in Redis by peer worker
                            del self._local[key]
                            if self.conn_manager:
                                self.conn_manager.record_success()
                            raise KeyError(key)
                        redis_obj = self.model_cls.model_validate_json(raw)
                        if hasattr(redis_obj, "metadata"):
                            redis_obj.metadata["is_degraded"] = False
                            redis_obj.metadata["storage_mode"] = "cluster_replicated"
                        if (getattr(redis_obj, "last_active", 0) > getattr(local_obj, "last_active", 0) or
                            getattr(redis_obj, "turn_count", 0) > getattr(local_obj, "turn_count", 0) or
                            getattr(redis_obj, "version", 0) > getattr(local_obj, "version", 0)):
                            self._local[key] = redis_obj
                            if self.conn_manager:
                                self.conn_manager.record_success()
                            return redis_obj
                        if self.conn_manager:
                            self.conn_manager.record_success()
                    except KeyError:
                        raise
                    except Exception as ex:
                        if self.conn_manager:
                            self.conn_manager.record_failure(ex)
                        logger.debug(f"[RedisStateMapping] Redis get error: {ex}")
                else:
                    if hasattr(local_obj, "metadata"):
                        local_obj.metadata["is_degraded"] = True
                        local_obj.metadata["storage_mode"] = "local_unreplicated"
                return local_obj

            r = self._get_redis()
            if r is not None:
                try:
                    raw = r.get(self._redis_key(key))
                    if raw is not None:
                        obj = self.model_cls.model_validate_json(raw)
                        if hasattr(obj, "metadata"):
                            obj.metadata["is_degraded"] = False
                            obj.metadata["storage_mode"] = "cluster_replicated"
                        self._local[key] = obj
                        if self.conn_manager:
                            self.conn_manager.record_success()
                        return obj
                except Exception as ex:
                    if self.conn_manager:
                        self.conn_manager.record_failure(ex)
                    logger.debug(f"[RedisStateMapping] Redis get error ({ex}), falling back to local for {key}")

            raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        with self._lock:
            if isinstance(value, dict):
                value = self.model_cls(**value)

            active_lock = self._get_active_configured_lock(key)
            if active_lock is not None:
                r = active_lock._acquired_client
                if r is None:
                    active_lock._mark_ownership_lost("missing_acquired_redis_client")
                    raise SessionLockAcquisitionError(
                        f"Cannot commit session '{key}': retained Redis lock client unavailable."
                    )
                if hasattr(value, "metadata"):
                    value.metadata["is_degraded"] = False
                    value.metadata["storage_mode"] = "cluster_replicated"
                    value.metadata.pop("degraded_reason", None)
                payload = value.model_dump_json() if hasattr(value, "model_dump_json") else json.dumps(value)
                try:
                    committed = r.eval(
                        self._LUA_COMMIT_WITH_LOCK,
                        2,
                        active_lock.lock_key,
                        self._redis_key(key),
                        active_lock.token,
                        str(self.ttl),
                        payload,
                    )
                except Exception as ex:
                    if self.conn_manager:
                        self.conn_manager.record_failure(ex)
                    active_lock._mark_ownership_lost(f"commit_error:{type(ex).__name__}")
                    raise SessionLockAcquisitionError(
                        f"Fail-closed session commit error for '{key}': {type(ex).__name__}"
                    ) from ex

                if not committed:
                    active_lock._mark_ownership_lost("commit_owner_mismatch_or_expired")
                    raise SessionLockAcquisitionError(
                        f"Fail-closed session commit aborted for '{key}': Redis lock ownership lost."
                    )

                self._local[key] = value
                if self.conn_manager:
                    self.conn_manager.record_success()
                return

            self._local[key] = value

            r = self._get_redis()
            if r is not None:
                try:
                    payload = value.model_dump_json() if hasattr(value, "model_dump_json") else json.dumps(value)
                    r.setex(self._redis_key(key), self.ttl, payload)
                    if hasattr(value, "metadata"):
                        value.metadata["is_degraded"] = False
                        value.metadata["storage_mode"] = "cluster_replicated"
                    if self.conn_manager:
                        self.conn_manager.record_success()
                except Exception as ex:
                    if self.conn_manager:
                        self.conn_manager.record_failure(ex)
                    if hasattr(value, "metadata"):
                        value.metadata["is_degraded"] = True
                        value.metadata["storage_mode"] = "local_unreplicated"
                        value.metadata["degraded_reason"] = str(ex)
                    logger.warning(
                        f"[RedisStateMapping] Write to Redis failed ({ex}) for key '{key}'. "
                        f"Session stored only in process-local heap. Non-distributed state risk."
                    )
            else:
                if hasattr(value, "metadata"):
                    value.metadata["is_degraded"] = True
                    value.metadata["storage_mode"] = "local_unreplicated"

    def __delitem__(self, key: str) -> None:
        with self._lock:
            active_lock = self._get_active_configured_lock(key)
            if active_lock is not None:
                r = active_lock._acquired_client
                if r is None:
                    active_lock._mark_ownership_lost("missing_acquired_redis_client")
                    raise SessionLockAcquisitionError(
                        f"Cannot delete session '{key}': retained Redis lock client unavailable."
                    )
                try:
                    deleted = r.eval(
                        self._LUA_DELETE_WITH_LOCK,
                        2,
                        active_lock.lock_key,
                        self._redis_key(key),
                        active_lock.token,
                    )
                except Exception as ex:
                    if self.conn_manager:
                        self.conn_manager.record_failure(ex)
                    active_lock._mark_ownership_lost(f"delete_error:{type(ex).__name__}")
                    raise SessionLockAcquisitionError(
                        f"Fail-closed session delete error for '{key}': {type(ex).__name__}"
                    ) from ex

                if not deleted:
                    active_lock._mark_ownership_lost("delete_owner_mismatch_or_expired")
                    raise SessionLockAcquisitionError(
                        f"Fail-closed session delete aborted for '{key}': Redis lock ownership lost."
                    )

                self._local.pop(key, None)
                if self.conn_manager:
                    self.conn_manager.record_success()
                return

            self._local.pop(key, None)
            r = self._get_redis()
            if r is not None:
                try:
                    r.delete(self._redis_key(key))
                    if self.conn_manager:
                        self.conn_manager.record_success()
                except Exception as ex:
                    if self.conn_manager:
                        self.conn_manager.record_failure(ex)
                    logger.warning(f"[RedisStateMapping] Failed to delete key {key} from Redis: {ex}")

    def __iter__(self):
        return iter(list(self.keys()))

    def __len__(self) -> int:
        return len(list(self.keys()))

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        with self._lock:
            r = self._get_redis()
            if r is not None:
                try:
                    exists = bool(r.exists(self._redis_key(key)))
                    if not exists and key in self._local:
                        del self._local[key]
                    if self.conn_manager:
                        self.conn_manager.record_success()
                    return exists
                except Exception as ex:
                    if self.conn_manager:
                        self.conn_manager.record_failure(ex)
                    logger.debug(f"[RedisStateMapping] Redis exists error: {ex}")
            return key in self._local

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def keys(self) -> List[str]:
        with self._lock:
            all_keys = set(self._local.keys())
            r = self._get_redis()
            if r is not None:
                try:
                    pattern = f"{self.prefix}*"
                    cursor = 0
                    while True:
                        cursor, matched = r.scan(cursor=cursor, match=pattern, count=100)
                        for k in matched:
                            if isinstance(k, bytes):
                                k = k.decode("utf-8")
                            all_keys.add(k[len(self.prefix):])
                        if cursor == 0:
                            break
                    if self.conn_manager:
                        self.conn_manager.record_success()
                except Exception as ex:
                    if self.conn_manager:
                        self.conn_manager.record_failure(ex)
                    logger.debug(f"[RedisStateMapping] Redis scan keys error: {ex}")
            return list(all_keys)

    def values(self) -> List[Any]:
        with self._lock:
            res = []
            for k in self.keys():
                v = self.get(k)
                if v is not None:
                    res.append(v)
            return res

    def items(self) -> List[Tuple[str, Any]]:
        with self._lock:
            res = []
            for k in self.keys():
                v = self.get(k)
                if v is not None:
                    res.append((k, v))
            return res

    def clear(self) -> None:
        with self._lock:
            r = self._get_redis()
            if r is not None:
                try:
                    pattern = f"{self.prefix}*"
                    cursor = 0
                    while True:
                        cursor, matched = r.scan(cursor=cursor, match=pattern, count=100)
                        if matched:
                            r.delete(*matched)
                        if cursor == 0:
                            break
                    if self.conn_manager:
                        self.conn_manager.record_success()
                except Exception as ex:
                    if self.conn_manager:
                        self.conn_manager.record_failure(ex)
                    logger.warning(f"[RedisStateMapping] Redis clear error: {ex}")
            self._local.clear()


class SessionLockAcquisitionError(RuntimeError):
    """Raised fail-closed when a session lock cannot be acquired or safely retained."""


_ACTIVE_LOCKS_TLS = threading.local()


def _get_tls_lock_stack() -> List[Tuple[int, str, "SessionDistributedLock"]]:
    stack = getattr(_ACTIVE_LOCKS_TLS, "stack", None)
    if stack is None:
        stack = []
        _ACTIVE_LOCKS_TLS.stack = stack
    return stack


def _register_active_session_lock(lock: "SessionDistributedLock") -> None:
    mgr_key = id(lock.conn_manager) if lock.conn_manager is not None else id(lock._thread_lock)
    _get_tls_lock_stack().append((mgr_key, lock.session_id, lock))


def _unregister_active_session_lock(lock: "SessionDistributedLock") -> None:
    stack = _get_tls_lock_stack()
    for idx in range(len(stack) - 1, -1, -1):
        if stack[idx][2] is lock:
            stack.pop(idx)
            break


def _get_active_session_lock(
    conn_manager: Optional[RedisConnectionManager],
    session_id: str,
) -> Optional["SessionDistributedLock"]:
    stack = _get_tls_lock_stack()
    mgr_id = id(conn_manager) if conn_manager is not None else None
    for entry_mgr_id, entry_sid, lock in reversed(stack):
        if entry_sid != session_id:
            continue
        if mgr_id is None or entry_mgr_id == mgr_id:
            return lock
    return None


class SessionDistributedLock:
    """
    Fail-closed distributed mutual exclusion lock for session state mutations.
    Acquires local RLock first, requires Redis atomic SET NX PX when Redis is
    configured, renews lease atomically with owner token verification, and
    releases with owner-checked Lua CAS via the retained acquisition client.
    """
    _LUA_RENEW = """
    if redis.call('get', KEYS[1]) == ARGV[1] then
        return redis.call('pexpire', KEYS[1], ARGV[2])
    else
        return 0
    end
    """
    _LUA_RELEASE = """
    if redis.call('get', KEYS[1]) == ARGV[1] then
        return redis.call('del', KEYS[1])
    else
        return 0
    end
    """

    def __init__(
        self,
        session_id: str,
        conn_manager: Optional[RedisConnectionManager],
        thread_lock: threading.RLock,
        timeout: float = 5.0,
        lock_ttl_ms: int = 5000
    ):
        self.session_id = session_id
        self.conn_manager = conn_manager
        self._thread_lock = thread_lock
        self.timeout = float(timeout)
        self.lock_ttl_ms = max(20, int(lock_ttl_ms))
        self.lock_key = f"citylinc:lock:session:{session_id}"
        self.token = f"worker_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.acquired_redis = False
        self.acquired_thread = False
        self._acquired_client: Optional[Any] = None
        self._ownership_lost = False
        self._ownership_reason: Optional[str] = None
        self._state_lock = threading.Lock()
        self._renew_stop_event: Optional[threading.Event] = None
        self._renew_thread: Optional[threading.Thread] = None

    def _is_redis_configured(self) -> bool:
        return bool(
            self.conn_manager
            and (
                getattr(self.conn_manager, "is_configured", False)
                or bool(getattr(self.conn_manager, "redis_url", ""))
            )
        )

    @property
    def ownership_lost(self) -> bool:
        with self._state_lock:
            return self._ownership_lost

    def has_valid_ownership(self) -> bool:
        if not self.acquired_thread:
            return False
        with self._state_lock:
            if self._ownership_lost:
                return False
        return True

    def _mark_ownership_lost(self, reason: str) -> None:
        from backend.app.core.metrics import runtime_metrics

        runtime_metrics.inc_session_lock_failure()
        with self._state_lock:
            self._ownership_lost = True
            self._ownership_reason = reason

    def ensure_ownership(self, verify_redis: bool = False) -> None:
        if not self.has_valid_ownership():
            reason = self._ownership_reason or "lock_not_held"
            raise SessionLockAcquisitionError(
                f"Lost session lock ownership for '{self.session_id}' ({reason})."
            )
        if verify_redis and self._is_redis_configured():
            r = self._acquired_client
            if r is None:
                self._mark_ownership_lost("missing_acquired_redis_client")
                raise SessionLockAcquisitionError(
                    f"Lost session lock ownership for '{self.session_id}' (missing_acquired_redis_client)."
                )
            try:
                current = r.get(self.lock_key)
                if isinstance(current, bytes):
                    current = current.decode("utf-8", errors="replace")
            except Exception as ex:
                if self.conn_manager:
                    self.conn_manager.record_failure(ex)
                self._mark_ownership_lost(f"verify_error:{type(ex).__name__}")
                raise SessionLockAcquisitionError(
                    f"Failed verifying Redis lock ownership for '{self.session_id}': {type(ex).__name__}"
                ) from ex
            if current != self.token:
                self._mark_ownership_lost("owner_token_mismatch_or_expired")
                raise SessionLockAcquisitionError(
                    f"Lost session lock ownership for '{self.session_id}' (owner_token_mismatch_or_expired)."
                )

    def _renew_loop(self, stop_event: threading.Event, client: Any, renew_interval: float) -> None:
        while not stop_event.wait(timeout=renew_interval):
            try:
                renewed = client.eval(
                    self._LUA_RENEW,
                    1,
                    self.lock_key,
                    self.token,
                    str(self.lock_ttl_ms),
                )
                if not renewed:
                    self._mark_ownership_lost("owner_token_mismatch_or_expired")
                    logger.error(
                        f"[SessionDistributedLock] Lost Redis lock ownership during renewal for session {self.session_id}."
                    )
                    break
                if self.conn_manager:
                    self.conn_manager.record_success()
            except Exception as ex:
                if self.conn_manager:
                    self.conn_manager.record_failure(ex)
                self._mark_ownership_lost(f"renewal_error:{type(ex).__name__}")
                logger.error(
                    f"[SessionDistributedLock] Redis lock lease renewal failed for session {self.session_id}: {ex}"
                )
                break

    def _start_lease_renewer(self) -> None:
        if not self.acquired_redis or self._acquired_client is None:
            return
        ttl_sec = self.lock_ttl_ms / 1000.0
        renew_interval = max(0.005, min(ttl_sec / 3.0, 2.0))
        stop_event = threading.Event()
        thread = threading.Thread(
            target=self._renew_loop,
            args=(stop_event, self._acquired_client, renew_interval),
            name=f"session-lock-renew-{self.session_id[:16]}",
            daemon=True,
        )
        self._renew_stop_event = stop_event
        self._renew_thread = thread
        thread.start()

    def _stop_lease_renewer(self) -> None:
        stop_event = self._renew_stop_event
        thread = self._renew_thread
        if stop_event is not None:
            stop_event.set()
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=1.0)
        self._renew_stop_event = None
        self._renew_thread = None

    def _release_redis_lock(self) -> None:
        r = self._acquired_client or (self.conn_manager.get_client() if self.conn_manager else None)
        if r is not None:
            try:
                r.eval(self._LUA_RELEASE, 1, self.lock_key, self.token)
                if self.conn_manager:
                    self.conn_manager.record_success()
            except Exception as ex:
                if self.conn_manager:
                    self.conn_manager.record_failure(ex)
                logger.debug(f"[SessionDistributedLock] Redis lock release error: {ex}")
        self.acquired_redis = False
        self._acquired_client = None

    def __enter__(self):
        deadline = time.monotonic() + max(0.0, self.timeout)

        # 1. Acquire local thread lock first against single monotonic deadline
        if self.timeout <= 0:
            self.acquired_thread = self._thread_lock.acquire(blocking=False)
        else:
            remaining = deadline - time.monotonic()
            self.acquired_thread = self._thread_lock.acquire(timeout=remaining) if remaining > 0 else False

        if not self.acquired_thread:
            raise SessionLockAcquisitionError(
                f"Timed out acquiring local thread lock for session '{self.session_id}'."
            )

        # 2. When Redis is configured, distributed acquisition is mandatory (fail closed)
        try:
            if self._is_redis_configured():
                while True:
                    r = self.conn_manager.get_client()
                    if r is None:
                        raise SessionLockAcquisitionError(
                            f"Redis distributed lock unavailable for session '{self.session_id}'."
                        )
                    try:
                        res = r.set(self.lock_key, self.token, nx=True, px=self.lock_ttl_ms)
                    except Exception as ex:
                        self.conn_manager.record_failure(ex)
                        raise SessionLockAcquisitionError(
                            f"Redis lock acquire error for session '{self.session_id}': {type(ex).__name__}"
                        ) from ex

                    if res:
                        self.acquired_redis = True
                        self._acquired_client = r
                        with self._state_lock:
                            self._ownership_lost = False
                            self._ownership_reason = None
                        self.conn_manager.record_success()
                        self._start_lease_renewer()
                        break

                    now_mono = time.monotonic()
                    if now_mono >= deadline:
                        logger.warning(f"[SessionDistributedLock] Contention timeout for session {self.session_id}")
                        raise SessionLockAcquisitionError(
                            f"Timed out acquiring Redis distributed lock for session '{self.session_id}'."
                        )
                    time.sleep(min(0.01, max(0.001, deadline - now_mono)))

            _register_active_session_lock(self)
            return self
        except BaseException as exc:
            if isinstance(exc, SessionLockAcquisitionError):
                from backend.app.core.metrics import runtime_metrics

                runtime_metrics.inc_session_lock_failure()
            _unregister_active_session_lock(self)
            self._stop_lease_renewer()
            if self.acquired_redis:
                self._release_redis_lock()
            if self.acquired_thread:
                self._thread_lock.release()
                self.acquired_thread = False
            raise

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            self._stop_lease_renewer()
            if self.acquired_redis:
                self._release_redis_lock()
        finally:
            _unregister_active_session_lock(self)
            if self.acquired_thread:
                self._thread_lock.release()
                self.acquired_thread = False


class ContextEngine:
    """Manages multi-turn transit dialog context across active sessions and returning callers."""

    def __init__(self, redis_url: Optional[str] = None):
        self.redis_url = redis_url or settings.REDIS_URL or ""
        self.conn_manager = RedisConnectionManager(redis_url=self.redis_url)
        self._thread_locks: Dict[str, threading.RLock] = {}
        self._global_thread_lock = threading.RLock()

        self.sessions = RedisStateMapping(
            prefix="citylinc:session:",
            ttl_seconds=int(settings.SESSION_TTL_SECONDS) if hasattr(settings, "SESSION_TTL_SECONDS") else 1800,
            model_cls=SessionTransitContext,
            conn_manager=self.conn_manager,
            enforce_active_lock=True,
        )
        self.caller_memory = RedisStateMapping(
            prefix="citylinc:caller:",
            ttl_seconds=1800,
            model_cls=SessionTransitContext,
            conn_manager=self.conn_manager,
            enforce_active_lock=False,
        )
        self.semantic_corrections: Dict[str, Dict[str, Any]] = {}
        self.booking_service: Optional[Any] = None
        self.reload_semantic_corrections()

    @property
    def is_redis_available(self) -> bool:
        return self.conn_manager.is_available

    @is_redis_available.setter
    def is_redis_available(self, value: bool):
        self.conn_manager.is_available = value

    @property
    def is_degraded(self) -> bool:
        return self.conn_manager.is_degraded

    @is_degraded.setter
    def is_degraded(self, value: bool):
        self.conn_manager.is_degraded = bool(value)

    @property
    def redis_client(self) -> Optional[Any]:
        return self.conn_manager.get_client()

    @redis_client.setter
    def redis_client(self, value: Optional[Any]):
        self.conn_manager.client = value
        self.conn_manager.is_available = bool(value)

    def configure_redis(self, redis_url: str) -> bool:
        """Configures or reconnects Redis client."""
        self.redis_url = redis_url
        return self.conn_manager.connect(redis_url)

    def session_lock(
        self,
        session_id: str,
        timeout: float = 5.0,
        lock_ttl_ms: int = 5000,
    ) -> SessionDistributedLock:
        """Context manager providing fail-closed distributed lock for session mutations."""
        with self._global_thread_lock:
            if session_id not in self._thread_locks:
                self._thread_locks[session_id] = threading.RLock()
            t_lock = self._thread_locks[session_id]

        return SessionDistributedLock(
            session_id=session_id,
            conn_manager=self.conn_manager,
            thread_lock=t_lock,
            timeout=timeout,
            lock_ttl_ms=lock_ttl_ms,
        )

    def _assert_active_lock_ownership(self, session_id: str) -> None:
        """Prevents persistence if the active thread's lock lease failed renewal or lost ownership."""
        active_lock = _get_active_session_lock(self.conn_manager, session_id)
        if active_lock is not None:
            active_lock.ensure_ownership()

    def is_session_cluster_replicated(self, session_id: str) -> bool:
        """Returns True if the session state is safely replicated across the Redis cluster."""
        return self.sessions.is_cluster_replicated(session_id)

    def get_health_status(self) -> Dict[str, Any]:
        """Returns health and distributed readiness metrics."""
        return {
            "mode": "redis" if self.is_redis_available else "standalone",
            "redis_connected": bool(self.is_redis_available and not self.is_degraded),
            "is_degraded": self.is_degraded,
            "degraded_since": self.conn_manager.degraded_since,
            "consecutive_failures": self.conn_manager.consecutive_failures,
            "redis_url": _redact_redis_url(self.redis_url) if self.is_redis_available else None,
            "active_sessions_count": len(self.sessions),
            "cached_callers_count": len(self.caller_memory),
            "approved_corrections_count": len(self.semantic_corrections),
            "connection_pool": self.conn_manager.get_pool_stats()
        }

    def save_context(self, ctx: SessionTransitContext) -> None:
        """Persists session context to Redis and local store."""
        if not ctx or not ctx.session_id:
            return
        self._assert_active_lock_ownership(ctx.session_id)
        ctx.last_active = time.time()
        ctx.version += 1
        self.sessions[ctx.session_id] = ctx

    def reload_semantic_corrections(self) -> int:
        """Loads all supervisor-approved semantic corrections from storage into fast in-memory dictionary."""
        try:
            from backend.app.database.call_storage import call_storage
            corrections = call_storage.get_all_corrections(status="approved")
            self.semantic_corrections = {
                r["normalized_utterance"]: r for r in corrections if r.get("normalized_utterance")
            }
            logger.info(f"[ContextEngine] Loaded {len(self.semantic_corrections)} approved semantic corrections.")
            return len(self.semantic_corrections)
        except Exception as err:
            logger.warning(f"[ContextEngine] Failed to load semantic corrections: {err}")
            return 0

    def get_or_create_context(self, session_id: str, language: str = "mr-IN", caller_phone: Optional[str] = None) -> SessionTransitContext:
        """Retrieves or creates context state for a session."""
        self._assert_active_lock_ownership(session_id)
        norm_lang = "mr-IN"
        if language:
            if language.startswith("mr"):
                norm_lang = "mr-IN"
            elif language.startswith("hi"):
                norm_lang = "hi-IN"
            elif language.startswith("en"):
                norm_lang = "en-IN"

        ctx = self.sessions.get(session_id)
        if ctx is None:
            ctx = SessionTransitContext(session_id=session_id, language=norm_lang, caller_phone=caller_phone)
            logger.info(f"Initialized new transit context for session: {session_id}")
        else:
            if caller_phone and not ctx.caller_phone:
                ctx.caller_phone = caller_phone

        ctx.last_active = time.time()
        if not ctx.language_locked:
            ctx.language = norm_lang
        self._assert_active_lock_ownership(session_id)
        self.sessions[session_id] = ctx
        return ctx

    def get_context(self, session_id: str) -> Optional[SessionTransitContext]:
        """Retrieves active session context without creating one if it does not exist."""
        return self.sessions.get(session_id)

    def clear_booking_draft(self, session_id: str) -> None:
        """Clears any incomplete pass booking draft safely under session lock."""
        try:
            with self.session_lock(session_id):
                ctx = self.get_context(session_id)
                if ctx is not None and (
                    getattr(ctx, "booking_draft", None) is not None
                    or (isinstance(ctx.metadata, dict) and "pending_booking_commit" in ctx.metadata)
                ):
                    from backend.app.services.voice_bookings import clear_incomplete_booking_state
                    from backend.app.services.pass_booking_service import pass_booking_service
                    clear_incomplete_booking_state(
                        ctx,
                        booking_service=self.booking_service or pass_booking_service,
                    )
                    self.save_context(ctx)
        except Exception as err:
            logger.debug(f"[ContextEngine] Skipped booking draft cleanup for {session_id}: {err}")

    def clear_context(self, session_id: str):
        """Cleans up session context upon connection close."""
        self._assert_active_lock_ownership(session_id)
        if session_id in self.sessions:
            del self.sessions[session_id]

    def clear_journey_context(self, session_id: str):
        """Resets active journey origin/destination/route from session context upon user rejection."""
        self._assert_active_lock_ownership(session_id)
        ctx = self.get_context(session_id)
        if ctx:
            ctx.origin = None
            ctx.destination = None
            ctx.origin_display = None
            ctx.destination_display = None
            ctx.selected_rno = None
            ctx.selected_route_id = None
            ctx.selected_route_name = None
            ctx.active_policy_category = None
            ctx.active_domain_entities = []
            ctx.last_intent = "negation"
            self.save_context(ctx)

    def purge_caller_memory(self, caller_phone: str):
        """Completely removes stored cross-call context for a phone number."""
        if not caller_phone:
            return
        from backend.app.services.phone_normalizer import normalize_mobile_number
        is_valid, norm_phone, _ = normalize_mobile_number(caller_phone)
        if norm_phone and norm_phone in self.caller_memory:
            logger.info(f"[ContextEngine] Purged caller memory for {norm_phone} due to explicit rejection/reset.")
            del self.caller_memory[norm_phone]

    def save_caller_memory(self, caller_phone: str, session_id: str):
        """Preserves caller journey context for up to 30 minutes in case of disconnection/reconnection."""
        if not caller_phone:
            return
        from backend.app.services.phone_normalizer import normalize_mobile_number
        is_valid, norm_phone, _ = normalize_mobile_number(caller_phone)
        if not is_valid or not norm_phone:
            return
        ctx = self.get_context(session_id)
        if not ctx:
            return

        # If user explicitly negated or has no meaningful journey or pass inquiry, PURGE caller memory instead of caching!
        has_context = bool(ctx.origin or ctx.destination or ctx.selected_rno or ctx.last_intent in ("fare", "bus_pass"))
        if not has_context or ctx.last_intent == "negation":
            if norm_phone in self.caller_memory:
                del self.caller_memory[norm_phone]
                logger.info(f"[ContextEngine] Cleared caller context memory for {norm_phone} as journey was dismissed.")
            return

        ctx.last_active = time.time()
        ctx.caller_phone = norm_phone
        self.caller_memory[norm_phone] = ctx
        logger.info(
            f"[ContextEngine] Cached caller context memory for {norm_phone}: "
            f"origin='{ctx.origin}', dest='{ctx.destination}', rno='{ctx.selected_rno}', intent='{ctx.last_intent}'"
        )

    def get_returning_caller_context(self, caller_phone: str, max_age_seconds: float = 1800) -> Optional[SessionTransitContext]:
        """
        Retrieves active journey context if this phone number called within max_age_seconds (30 mins).
        Returns None if expired or no substantial transit context was established.
        """
        if not caller_phone:
            return None
        from backend.app.services.phone_normalizer import normalize_mobile_number
        is_valid, norm_phone, _ = normalize_mobile_number(caller_phone)
        if not is_valid or not norm_phone or norm_phone not in self.caller_memory:
            return None

        ctx = self.caller_memory[norm_phone]
        age = time.time() - ctx.last_active
        if age > max_age_seconds:
            logger.info(f"[ContextEngine] Caller memory for {norm_phone} expired ({age:.1f}s > {max_age_seconds}s). Purging.")
            del self.caller_memory[norm_phone]
            return None

        # Return only if meaningful transit context exists
        has_context = bool(ctx.origin or ctx.destination or ctx.selected_rno or ctx.last_intent == "fare")
        if not has_context:
            return None

        ctx.last_active = time.time()
        self.caller_memory[norm_phone] = ctx
        return ctx

    def attach_returning_context(self, caller_phone: str, new_session_id: str) -> Optional[SessionTransitContext]:
        """Attaches preserved caller memory to a new call session upon reconnect with context inheritance."""
        saved_ctx = self.get_returning_caller_context(caller_phone)
        if not saved_ctx:
            return None

        new_ctx = SessionTransitContext(session_id=new_session_id)
        new_ctx.inherit_from(saved_ctx, preserve_journey=True)
        new_ctx.caller_phone = caller_phone
        new_ctx.language_locked = True
        new_ctx.awaiting_language_selection = False
        new_ctx.last_active = time.time()
        self.sessions[new_session_id] = new_ctx
        logger.info(f"[ContextEngine] Restored cross-call context for {caller_phone} into session {new_session_id}")
        return new_ctx

    def generate_reconnection_greeting(self, ctx: SessionTransitContext, lang: str = "mr-IN") -> str:
        """Generates courteous, natural conversational greeting welcoming back a reconnected caller."""
        effective_lang = ctx.language or lang or "mr-IN"
        orig = ctx.origin_display or ctx.origin
        dest = ctx.destination_display or ctx.destination

        def _spoken_name(place_name: Optional[str], target_lang: str) -> Optional[str]:
            if not place_name:
                return None
            try:
                from backend.app.services.route_engine import route_engine
                res = route_engine.resolve_place(place_name)
                if target_lang.startswith("mr") or target_lang.startswith("hi"):
                    if res and res.display_name_mr:
                        clean = res.display_name_mr.split("(")[0].replace("/", "").strip()
                        return clean if clean else place_name
                elif res and res.display_name_en:
                    return res.display_name_en
            except Exception:
                pass
            return place_name

        orig_clean = _spoken_name(orig, effective_lang) or orig
        dest_clean = _spoken_name(dest, effective_lang) or dest

        if orig_clean and dest_clean:
            greetings = {
                "mr-IN": f"नमस्कार! आपण नुकताच {orig_clean} ते {dest_clean} प्रवासाबाबत विचारत होता आणि आपला कॉल कट झाला होता. आपण तिथूनच पुढे बोलायचे का?",
                "hi-IN": f"नमस्ते! आप अभी {orig_clean} से {dest_clean} यात्रा के बारे में बात कर रहे थे और कॉल कट गया था। क्या वहीं से आगे बात करें?",
                "en-IN": f"Welcome back! You were just inquiring about travel between {orig_clean} and {dest_clean} when the call was cut. Shall we continue from there?"
            }
            return greetings.get(effective_lang, greetings["mr-IN"])
        elif dest_clean:
            greetings = {
                "mr-IN": f"नमस्कार! आपण नुकताच {dest_clean} ला जाण्याबाबत विचारत होता आणि कॉल कट झाला होता. आपण तिथूनच पुढे बोलायचे का?",
                "hi-IN": f"नमस्ते! आप अभी {dest_clean} जाने के बारे में बात कर रहे थे और कॉल कट गया था। क्या वहीं से आगे बात करें?",
                "en-IN": f"Welcome back! You were just asking about going to {dest_clean} when the call was disconnected. Shall we continue?"
            }
            return greetings.get(effective_lang, greetings["mr-IN"])
        elif ctx.last_intent == "fare":
            greetings = {
                "mr-IN": "नमस्कार! आपण नुकताच सिटीलिंक बस पास आणि तिकीट दराबाबत विचारत होता आणि कॉल कट झाला होता. आपण तिथूनच पुढे बोलायचे का?",
                "hi-IN": "नमस्ते! आप अभी सिटीलिंक बस पास और किराए के बारे में बात कर रहे थे और कॉल कट गया था। क्या वहीं से आगे बात करें?",
                "en-IN": "Welcome back! You were just asking about CityLinc bus pass and fares when the call was disconnected. Shall we continue?"
            }
            return greetings.get(effective_lang, greetings["mr-IN"])

        greetings = {
            "mr-IN": "नमस्कार! आपला कॉल नुकताच डिस्कनेक्ट झाला होता. सिटीलिंक बस सेवेबाबत मी आपल्याला कशी मदत करू?",
            "hi-IN": "नमस्ते! आपका कॉल अभी डिस्कनेक्ट हो गया था। सिटीलिंक बस सेवा में मैं आपकी क्या मदद करूँ?",
            "en-IN": "Welcome back! Your call was disconnected. How can I assist you with CityLinc buses?"
        }
        return greetings.get(effective_lang, greetings["mr-IN"])

    def cleanup_expired(self, ttl_seconds: float = 1800) -> int:
        """Removes transit contexts inactive longer than ttl_seconds."""
        now = time.time()
        expired = [sid for sid, ctx in list(self.sessions.items()) if (now - ctx.last_active) > ttl_seconds]
        for sid in expired:
            self.clear_context(sid)
        expired_callers = [phone for phone, ctx in list(self.caller_memory.items()) if (now - ctx.last_active) > ttl_seconds]
        for phone in expired_callers:
            del self.caller_memory[phone]
        if expired or expired_callers:
            logger.info(f"[ContextEngine] Purged {len(expired)} session contexts and {len(expired_callers)} caller memories.")
        return len(expired) + len(expired_callers)

    def _response(
        self,
        msg: str,
        intent: str,
        map_action: Optional[Dict[str, Any]] = None,
        is_terminated: bool = False,
        lang: str = "mr-IN",
        handled_deterministically: bool = True,
        speech_text: Optional[str] = None,
        chat_text: Optional[str] = None,
        ignore_playback: bool = False
    ) -> Dict[str, Any]:
        """Wraps deterministic turn response with natural spoken phonetic text for TTS."""
        spoken_raw = speech_text if speech_text else msg
        display_chat = chat_text if chat_text else (speech_text if speech_text else msg)
        return {
            "handled_deterministically": handled_deterministically,
            "response_text": msg,
            "text": msg,
            "chat_text": display_chat,
            "speech_text": format_text_for_speech(spoken_raw, lang) if spoken_raw else "",
            "intent": intent,
            "map_action": map_action,
            "is_terminated": is_terminated,
            "ignore_playback": ignore_playback
        }

    @staticmethod
    def _normalize_termination_text(text: str) -> str:
        clean = unicodedata.normalize("NFC", str(text or "")).lower()
        clean = re.sub(r"[\u0964\u0965\u2026.,!?;:\"'“”‘’`()]+", " ", clean)
        return re.sub(r"\s+", " ", clean).strip()

    @staticmethod
    def _is_historical_call_reference(norm: str) -> bool:
        """Detects historical/past-tense descriptions of a prior disconnected call."""
        if not norm:
            return False
        explicit_current_exit = [
            r'\b(?:goodbye|bye|bye\s*bye|end\s+(?:the\s+)?call|hang\s*up|cut\s*the\s*call)\b',
            r'(?<![\u0900-\u097F])(?:आता\s*(?:कॉल|फोन)?\s*(?:बंद|कट)\s*करा|कॉल\s*बंद\s*करा|कॉल\s*कट\s*करा|फोन\s*ठेवा|मला\s*(?:आता|सध्या|पुढे)?\s*बोलायच[ेयं]\s*नाही|कॉल\s*काट\s*दो|बंद\s*कर\s*(?:दो|देंगे|करो)|अलविदा)(?![\u0900-\u097F])',
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in explicit_current_exit):
            return False

        historical_markers = [
            r'(?:मागच्या|अगोदरच्या|आधीच्या|पूर्वीच्या|गेल्या|मागील|पिछले|पिछली|पहले|अगोदर|पूर्वी)',
            r'(?:मिनिटांनी|मिनिटाच्या|मिनिटामुळे|मिनिटांमुळे|मिनिटानंतर|मिनिटात|minute|minutes\s*ago)',
            r'\b(?:previous|earlier|last\s+call|before)\b',
        ]
        past_tense_cues = [
            r'(?:कट\s*(?:झाला|झाली|झाले|होऊन\s*गेला|हो\s*गया|हो\s*गई|गया|गई)|बंद\s*(?:झाला|हो\s*गया)|तुटला)',
            r'(?:घेतली\s*होती|केली\s*होती|झाला\s*होता|झाले\s*होते|गया\s*था|गई\s*थी|होता|होती|होते)',
            r'\b(?:got\s+cut|was\s+cut|disconnected|dropped|had\s+paid|paid\s+earlier)\b',
        ]
        return any(re.search(pat, norm, re.IGNORECASE) for pat in historical_markers) or any(
            re.search(pat, norm, re.IGNORECASE) for pat in past_tense_cues
        )

    @staticmethod
    def _is_ambiguous_termination_utterance(norm: str) -> bool:
        """Detects ambiguous call-stop/cut phrasing requiring caller confirmation before hanging up."""
        if not norm:
            return False
        ambiguous_patterns = [
            r'(?:कॉल|फोन)\s*(?:कट\s*(?:होतोय|होत\s*आहे|होईल\s*का|झाला\s*का)|बंद\s*(?:करू\s*का|झाला\s*का|होईल\s*का)|ठेवायचा\s*का)',
            r'(?:कॉल|फोन)\s*(?:बंद|कट)\s*(?:करायचा\s*का|करना\s*है\s*क्या|काट\s*दूँ\s*क्या)',
            r'\b(?:should\s+(?:i|we)\s+(?:end|cut)\s+(?:the\s+)?call|continue\s+or\s+end|call\s+(?:is\s+)?cutting)\b',
        ]
        return any(re.search(pat, norm, re.IGNORECASE) for pat in ambiguous_patterns)

    def check_termination(self, text: str) -> bool:
        """Checks if user explicitly requested to end the current conversation."""
        norm = self._normalize_termination_text(text)
        if self._is_historical_call_reference(norm):
            return False
        return any(re.search(pat, norm, re.IGNORECASE) for pat in TERMINATION_PATTERNS)

    def check_polite_thanks(self, text: str) -> bool:
        """Checks if user expressed polite thanks without ending conversation."""
        norm = re.sub(r'[\u0964\u0965\.,!\?]+', ' ', text).lower().strip()
        if self.check_termination(text):
            return False
        return any(re.search(pat, norm, re.IGNORECASE) for pat in POLITE_THANKS_PATTERNS)

    def is_genuine_bus_pass_query(self, text: str) -> bool:
        """
        Determines whether user query is genuinely inquiring about a transit bus pass.
        Prevents false collisions from Marathi/Hindi locative postpositions ('पासून', 'च्यापासून', 'के पास', 'जवळपास', etc.).
        Delegates directly to HybridPolicyEngine.has_genuine_pass_entity for single-path consistency.
        """
        from backend.app.services.hybrid_policy_engine import hybrid_policy_engine
        return hybrid_policy_engine.has_genuine_pass_entity(text)

    def is_transit_relevant(self, text: str, ctx: Optional[SessionTransitContext] = None) -> bool:
        """
        Determines whether the utterance has any transit relevance or direct assistant interaction.
        Filters out ambient room chatter, third-party phone conversations, and unrelated background speech.
        """
        norm = text.lower().strip()
        if not norm or len(norm) < 2:
            return False

        # Active booking draft or explicit booking request is always transit-relevant
        from backend.app.services.voice_bookings import is_booking_turn
        if is_booking_turn(text, ctx=ctx):
            return True

        # If user explicitly asked about a transit pass
        if self.is_genuine_bus_pass_query(text):
            return True

        # Out-of-domain intercity queries (e.g. 'मला पुण्याला जायचं आहे', 'पुण्यासाठी बस आहे का')
        from backend.app.services.citylinc_knowledge import detect_intercity_destination
        if detect_intercity_destination(norm):
            return True

        # Questions about Nashik city, sightseeing, or CityLinc transit addressed to assistant
        if any(p in norm for p in ["नाशिक", "nashik", "citylinc", "सिटीलिंक"]):
            if any(q in norm for q in ["काय", "कोणते", "कोणता", "कोणती", "कसे", "कुठे", "what", "which", "where", "how", "tell", "सांगा", "माहिती", "फिरण्यासाठी", "फिरणे", "घूमना"]):
                return True

        # Conversational markers addressed to assistant
        if self.check_termination(text) or self.check_polite_thanks(text):
            return True

        conversational_markers = [
            "सिटीलिंक", "citylinc", "सहाय्यक", "assistant", "नमस्कार", "hello", "hi", "नमस्ते", "सुप्रभात", "प्रणाम",
            "धन्यवाद", "thank you", "thanks", "बाय", "bye", "अलविदा", "मदत", "help",
            "थँक्यू", "थैंक यू", "थँक यू", "थैंक्यू", "शुक्रिया", "आभार",
            "ऐका", "लक्ष द्या", "समजलं", "लक्षात आलं", "स्टडी", "study", "अभ्यास"
        ]
        if any(m in norm for m in conversational_markers):
            return True

        # Explicit language change / language preference requests (e.g. 'क्या आप हिंदी में बात कर सकते हैं?', 'इंग्लिशमध्ये ही माहिती दे')
        lang_switch_patterns = [
            r'हिंदी\s*(?:में|बोल|बोलो|बात|सांगा|करायची)',
            r'hindi\s*(?:me|mein|speak|talk)',
            r'इंग्लिश\s*(?:मध्ये|बोल|बोला|सांगा)',
            r'इंग्रजी\s*(?:मध्ये|बोल|बोला|सांगा)',
            r'(?:in\s+)?english',
            r'मराठी\s*(?:मध्ये|त|बोल|बोला|सांगा)',
            r'marathi\s*(?:me|mein|speak|talk)'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in lang_switch_patterns):
            return True

        # Short conversational acknowledgments/negations
        words = set(re.findall(r'[\u0900-\u097Fa-zA-Z0-9]+', norm))
        aff_neg_words = {"हो", "होय", "बरं", "नाही", "नको", "ठीक", "ओके", "ok", "okay", "yes", "yeah", "sure", "no", "nope"}
        if len(words) <= 3 and any(w in aff_neg_words for w in words):
            return True

        # Core transit terminology (supports Marathi inflected suffixes like 'बसमध्ये', 'बसमधून', 'गाडीत', 'तिकिटाचे')
        transit_prefixes = (
            "बस", "गाडी", "गाड्या", "रूट", "मार्ग", "थांब", "स्टॉप", "तिकीट", "तिकिट", "भाड", "किराया", "टिकट",
            "वेळापत्रक", "वेळ", "टाइम", "डिपो", "स्थानक", "स्टँड", "वाहक", "कंडक्टर", "हेल्पलाइन", "तक्रार",
            "लगेज", "सामान", "चलो", "स्मार्ट", "सवलत", "सवलती", "दिव्यांग", "अपंग", "ज्येष्ठ", "रुग्णालय", "दवाखाना", "हॉस्पिटल",
            "पाकीट", "पर्स", "विसर", "हरवल", "छूट", "buses", "routes", "stops", "stations", "fares", "tickets",
            "timetable", "schedule", "timing", "depot", "conductor", "helpline", "complaint", "lost",
            "luggage", "baggage", "concession", "hospital", "transit", "chalo", "माणूस", "माणसा", "ऑपरेटर", "operator", "human"
        )
        if any(any(w.startswith(p) for p in transit_prefixes) for w in words):
            return True

        transit_core_keywords = {
            "बस", "गाडी", "गाड्या", "रूट", "मार्ग", "थांबा", "थांबे", "स्टॉप", "तिकीट", "तिकिट", "भाडं", "भाडे", "किराया", "टिकट",
            "वेळापत्रक", "वेळ", "टाइम", "टाइमिंग", "डिपो", "स्थानक", "स्टँड", "वाहक", "कंडक्टर", "हेल्पलाइन", "तक्रार",
            "लगेज", "सामान", "चलो", "स्मार्ट", "सवलत", "सवलती", "दिव्यांग", "अपंग", "ज्येष्ठ", "रुग्णालय", "दवाखाना", "हॉस्पिटल",
            "bus", "buses", "route", "routes", "stop", "stops", "station", "stations", "fare", "fares", "ticket", "tickets",
            "timetable", "schedule", "timing", "timings", "depot", "conductor", "helpline", "complaint",
            "luggage", "baggage", "concession", "hospital", "clinic", "transit", "chalo",
            "गाड़ी", "किराया", "समय", "सारणी", "अस्पताल", "माणूस", "माणसाशी", "ऑपरेटर", "operator", "human",
            "tikit", "bhade", "bhad", "paise", "kiraya", "savlat", "choot",
            "haravla", "haravali", "haravli", "haravle", "visarla", "visarli", "visarlo",
            "rahili", "rahila", "rahile", "kho", "gaya", "gayi",
            "kadhi", "kuthe", "kahan", "kitna", "kiti", "kasa", "kadhaycha",
            "chalte", "chalel", "madhe", "varun", "pasun", "paryant",
            "takrar", "shikayat", "thamba", "gadi", "marg", "vel", "velapatrak",
            "jaycha", "jayche", "jana", "jaana"
        }
        if any(tok in transit_core_keywords for tok in words):
            return True

        # Transit movement connectors
        transit_travel_connectors = [
            r'वरून', r'पासून', r'पर्यंत', r'ला\s+जायचं', r'कसं\s+जाऊ', r'जाण्यासाठी', r'निघायचं', r'पोहोचायचं', r'जाते\s+का', r'थांबते\s+का',
            r'गाडी\s+कधी', r'बस\s+कधी', r'कधी\s+निघते', r'कधी\s+येईल', r'पोहोचेल', r'पोहोचणार', r'पोचवेल', r'किती\s*वेळ',
            r'(?<![\u0900-\u097F])से(?![\u0900-\u097F])', r'(?<![\u0900-\u097F])तक(?![\u0900-\u097F])',
            r'जाना\s+है', r'पहुंचना\s+है', r'जाती\s+है', r'रुकती\s+है', r'कैसे\s+जाएं',
            r'(?:बस|गाडी|गाड़ी|रूट)\s+कब\s*है', r'(?:बस|गाडी|गाड़ी|रूट)\s+कधी\s*आहे', r'कब\s+आएगी', r'कब\s+छूटेगी',
            r'\bhow\s+to\s+reach\b', r'\bhow\s+to\s+go\b', r'\bhow\s+can\s+i\b', r'\bwant\s+to\s+go\b', r'\bnext\s+bus\b', r'\btravel\s+from\b'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in transit_travel_connectors):
            return True

        # Route number match (e.g. 201, route 131)
        if re.search(r'\b(?:मार्ग|route|बस|रूट)?\s*\d{2,4}[a-zA-Z]?\b', norm):
            return True

        # Stop / Landmark resolution
        from backend.app.services.stops_registry import stops_registry
        res = stops_registry.resolve(text)
        if res and res.matched_station_ids:
            return True

        from backend.app.services.citylinc_knowledge import LOCATION_ALIASES
        for alias_list in LOCATION_ALIASES.values():
            if any(al in norm for al in alias_list):
                return True

        # Follow-up questions when an active journey is in progress
        if ctx and (ctx.selected_rno or ctx.origin):
            journey_followup_terms = ["कुठे", "थांबा", "वेळ", "मिनिटे", "कधी", "तिकीट", "उतरायचं", "बदलायची", "उतरें", "उतरना"]
            if any(t in norm for t in journey_followup_terms):
                return True

        # Follow-up questions when policy / bus pass / fare discussion is active
        if ctx and (ctx.active_policy_category or ctx.last_intent == "fare" or (ctx.last_intent and "pass" in ctx.last_intent)):
            lost_belonging_terms = (
                "मोबाईल", "मोबाइल", "फोन", "बॅग", "पिशवी", "पर्स", "पाकीट", "पाकिट",
                "सामान", "लगेज", "वस्तू", "वस्तु", "mobile", "phone", "bag", "wallet", "purse", "luggage"
            )
            has_pass_word = any(pw in norm for pw in ("पास", "pass", "कार्ड", "card", "डुप्लिकेट", "duplicate", "रिन्यू", "renew"))
            if any(bt in norm for bt in lost_belonging_terms) and not has_pass_word:
                return True  # Still transit-relevant (lost property on bus), handled by helpline/lost-and-found rather than pass renewal
            pass_followup_terms = [
                "अप्लाय", "अर्ज", "कसं", "कसे", "कसा", "कशी", "कुठे", "मिळेल", "form", "फॉर्म", "apply", "how", "documents", "कागदपत्रे",
                "कुठून", "काढू", "काढायचा", "काढायची", "काढायचं", "घेऊ", "घ्यायचा", "मिळतो", "केंद्रावर", "काउंटर", "बसमध्ये", "कंडक्टर",
                "सांगितलं", "ऐकलं", "सांग", "दे", "माहिती", "info", "details",
                "किती", "पैसे", "खर्च", "दर", "किंमत", "लागतील", "पडेल", "शुल्क", "चार्ज",
                "मुदत", "रिन्यू", "कालावधी", "validity", "valid", "कधीपर्यंत", "संपल्यावर", "हरवला", "डुप्लिकेट",
                "cost", "price", "rate", "rates", "fee", "how much", "charges", "renew", "lost"
            ]
            if any(t in norm for t in pass_followup_terms):
                return True

            # If HybridPolicyEngine matches this turn using active context, it is transit relevant
            try:
                from backend.app.services.hybrid_policy_engine import hybrid_policy_engine
                pol_match = hybrid_policy_engine.match(
                    text,
                    active_domain_entities=ctx.active_domain_entities,
                    active_category=ctx.active_policy_category,
                    context=ctx
                )
                if pol_match.matched:
                    return True
            except Exception:
                pass

        return False

    @staticmethod
    def _detect_language_switch_intent(norm: str) -> Optional[str]:
        if any(re.search(p, norm, re.IGNORECASE) for p in [
            r'हिंदी\s*(?:त|मध्ये|में)?\s*(?:बोल|बोला|बोलो|बात|सांगा|करायची|करो)',
            r'hindi\s*(?:me|mein|speak|talk)',
            r'can\s+you\s+speak\s+hindi',
            r'speak\s+(?:in\s+)?hindi'
        ]):
            return "language_switch_hi"
        has_transit_stop_ctx = any(w in norm for w in [
            "थांब्या", "थांबा", "स्टॉप", "जायचं", "जायचे", "जाना", "बस", "गाडी", "रूट", "मार्ग",
            "तिकीट", "भाडे", "english school", "stop", "station", "route", "bus", "ticket", "fare"
        ])
        if not has_transit_stop_ctx and any(re.search(p, norm, re.IGNORECASE) for p in [
            r'(?:इंग्लिश|इंग्रजी)\s*(?:मध्ये|त)\s*(?:बोल|बोला|बोलू|सांगा|दे|द्या|सांग)',
            r'(?:talk|speak|reply|give|tell)\s+(?:in\s+)?english',
            r'can\s+you\s+speak\s+english'
        ]):
            return "language_switch_en"
        if any(re.search(p, norm, re.IGNORECASE) for p in [
            r'मराठी\s*(?:मध्ये|त|में)?\s*(?:बोल|बोला|सांगा)',
            r'marathi\s*(?:me|mein|speak|talk)',
            r'can\s+you\s+speak\s+marathi',
            r'speak\s+(?:in\s+)?marathi'
        ]):
            return "language_switch_mr"
        return None

    def detect_intent(self, text: str, ctx: SessionTransitContext) -> str:
        """
        Classifies incoming user intent into:
        - 'termination': user explicitly requested to end
        - 'thanks': user thanked assistant
        - 'location_declaration': user states current location ('मी KBT Circle जवळ आहे')
        - 'hospital_count': total hospitals query
        - 'nearby_hospital': nearest hospital query
        - 'hospital_distance': hospital walking/spatial distance query
        - 'hospital_navigation': hospital directions / navigation query
        - 'route_search': origin to destination pathfinding
        - 'next_bus': next bus query
        - 'timetable': timetable / departures query
        - 'fare': ticket price / bus pass query
        - 'stops': query about stops of a route
        - 'greeting': greetings
        - 'general': general query
        """
        norm = normalize_stt_phonetics(text).lower().strip()
        norm = re.sub(r'[\u0964\u0965\.,!\?]+', ' ', norm).strip()
        for d_char, a_digit in DEVANAGARI_DIGITS.items():
            norm = norm.replace(d_char, a_digit)

        # Number Pronunciation Preference Intent (takes priority over language switch / choice)
        num_pronounce_patterns = [
            r'(?:आकडे|संख्या|अंक|नंबर|numbers?|digits?)\s+(?:मराठीत?|हिंदीत?|इंग्रजीत?|marathi|hindi|english|मराठी|हिंदी|इंग्लिश|इंग्रजी)',
            r'(?:मराठीत?|हिंदीत?|इंग्रजीत?|marathi|hindi|english)\s+(?:आकडे|संख्या|अंक|नंबर|numbers?|digits?)',
            r'(?:speak|tell|say|pronounce)\s+(?:numbers?|digits?)\s+(?:in\s+)?(?:marathi|hindi|english)',
            r'(?:speak|tell|say)\s+in\s+(?:marathi|hindi|english)\s+(?:numbers?|digits?)',
            r'\b(?:आकडे|संख्या|अंक|नंबर)\s*(?:मराठीत|हिंदीत|इंग्रजीत|मराठी\s*मध्ये|हिंदी\s*मध्ये|इंग्रजी\s*मध्ये)\b'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in num_pronounce_patterns):
            return "number_pronunciation_preference"

        # 0A. Language Selection Choice (When caller responds to initial IVR language prompt)
        if ctx and getattr(ctx, "awaiting_language_selection", False):
            # Check explicit language switch requests first
            if any(re.search(p, norm, re.IGNORECASE) for p in [
                r'हिंदी\s*(?:त|मध्ये|में)?\s*(?:बोल|बोला|बोलो|बात|सांगा|करायची|करो)',
                r'hindi\s*(?:me|mein|speak|talk)',
                r'can\s+you\s+speak\s+hindi',
                r'speak\s+(?:in\s+)?hindi'
            ]):
                return "language_switch_hi"
            has_transit_content = any(w in norm for w in [
                "थांब्या", "थांबा", "स्टॉप", "जायचं", "जायचे", "जाना", "बस", "गाडी", "रूट", "मार्ग",
                "तिकीट", "तिकिट", "भाडे", "भाडं", "किराया", "पास", "english school", "stop", "station",
                "route", "bus", "fare", "ticket", "timings", "timing", "tikit", "bhade", "haravla",
                "haravali", "rahili", "kho gaya", "cbs", "dwarka", "nashik road", "nimani", "panchavati"
            ])
            if not has_transit_content and any(re.search(p, norm, re.IGNORECASE) for p in [
                r'(?:इंग्लिश|इंग्रजी)\s*(?:मध्ये|त)\s*(?:बोल|बोला|बोलू|सांगा|दे|द्या|सांग)',
                r'(?:talk|speak|reply|give|tell)\s+(?:in\s+)?english',
                r'can\s+you\s+speak\s+english'
            ]):
                return "language_switch_en"
            if any(re.search(p, norm, re.IGNORECASE) for p in [
                r'मराठी\s*(?:मध्ये|त|में)?\s*(?:बोल|बोला|सांगा)',
                r'marathi\s*(?:me|mein|speak|talk)',
                r'can\s+you\s+speak\s+marathi',
                r'speak\s+(?:in\s+)?marathi'
            ]):
                return "language_switch_mr"

            t_choice = re.sub(r'[,\.!\?।]+', ' ', norm).strip()
            t_choice = re.sub(r'\s+', ' ', t_choice)
            if not has_transit_content:
                # Marathi
                if t_choice in {"मराठी", "marathi", "१", "1", "एक", "एक नंबर", "मराठीत", "मराठीमध्ये"} or re.search(r'^(?:मराठी|marathi)\s*(?:मध्ये|त|बोला|please)?$', t_choice):
                    return "language_choice_mr"
                # Hindi
                if t_choice in {"हिंदी", "hindi", "हिन्दी", "२", "2", "दोन", "दो", "दो नंबर", "हिंदीत", "हिंदीमें"} or re.search(r'^(?:हिंदी|हिन्दी|hindi)\s*(?:में|मे|बोला|बोलिए|please)?$', t_choice):
                    return "language_choice_hi"
                # English
                if t_choice in {"इंग्रजी", "इंग्लिश", "english", "३", "3", "तीन", "तीन नंबर", "इंग्रजीत", "इंग्लिशमध्ये", "in english"} or re.search(r'^(?:इंग्रजी|इंग्लिश|english)\s*(?:मध्ये|त|बोला|please)?$', t_choice):
                    return "language_choice_en"
                # Misrecognized / phonetic language attempts while awaiting explicit selection (e.g. 'महाराज.' for 'मराठी')
                misrecognized_lang_tokens = {
                    "महाराज", "मराठा", "माराठी", "मरठी", "मरती", "मराठे",
                    "हिंडी", "इंडी", "इंग्लीश", "इंगलिश", "maharaj", "maratha", "marati", "hinde", "inglish",
                }
                if t_choice in misrecognized_lang_tokens:
                    return "language_selection_retry"

        # 1. Termination
        if self.check_termination(norm):
            return "termination"

        # 1B. Repeat & Explicit Language Switch (preserve active booking draft across repeats/language lock notices)
        repeat_patterns = [
            r'(?:परत|पुन्हा|एकदा\s*पुन्हा|आणखी\s*एकदा)\s*(?:सांगा|बोला|सांग|बोल)',
            r'(?:ऐकू|आवाज)\s*(?:आला\s*नाही|गेला|कटला|येत\s*नाही|आली\s*नाही)',
            r'\b(?:repeat|say\s*again|pardon|come\s*again)\b',
            r'(?:फिर\s*से|दोबारा|एक\s*बार\s*और)\s*(?:बोलो|बताओ|कहिए|बोलिए)',
            r'\b(?:आवाज\s*कट\s*गया|सुनाई\s*नहीं\s*दिया|आवाज\s*नहीं\s*आई)\b'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in repeat_patterns):
            return "repeat"

        # 1B-2. Language Switch Intent (checked before booking so language-lock guard holds mid-booking)
        lang_switch = self._detect_language_switch_intent(norm)
        if lang_switch is not None:
            return lang_switch

        # 1B-3. Ambiguous call-ending / audio-cut phrasing (ask continue vs end instead of hanging up)
        if not self._is_historical_call_reference(norm) and self._is_ambiguous_termination_utterance(norm):
            return "termination_clarification"

        # 1C. Deterministic Bus Pass Appointment Booking State Machine
        # Prioritized BEFORE static pass FAQs, acknowledgment/negation, and location parsing
        # so multi-turn booking answers ('हो', 'नाही', 'नाशिक रोड', applicant names) never collide.
        from backend.app.services.voice_bookings import has_active_booking_draft, is_booking_request
        if has_active_booking_draft(ctx) or is_booking_request(norm, ctx=ctx):
            return "pass_booking"

        # 2. Polite thanks
        if self.check_polite_thanks(norm):
            return "thanks"

        # 2A-PRE. Dynamic Self-Learned Corrections Cache (Closed-Loop Continuous Improvement)
        norm_key = re.sub(r'[\u0964\u0965\.,!\?]+', ' ', norm)
        norm_key = re.sub(r'\s+', ' ', norm_key).strip()
        learned = self.semantic_corrections.get(norm_key)
        if learned and float(learned.get("confidence", 0.0)) >= 0.8:
            corr_intent = learned["corrected_intent"]
            logger.info(f"[SelfLearning] Applied dynamic learned correction: '{norm_key}' -> '{corr_intent}'")
            try:
                from backend.app.database.call_storage import call_storage
                call_storage.increment_correction_hit(norm_key)
            except Exception:
                pass
            return corr_intent

        # 2A-0. Out-of-Domain Intercity Query (e.g. Pune, Delhi, Mumbai, Shirdi, Dhule, Nagpur, etc.)
        from backend.app.services.citylinc_knowledge import detect_intercity_destination
        if detect_intercity_destination(norm) is not None:
            return "intercity_out_of_domain"

        # 2A-1. Conversational Affirmation / Acknowledgment (e.g. "हो.", "हो, बरं सर.", "बरं सर", "होय दादा", "ठीक आहे", "ओके", "yes")
        clean_ack = re.sub(r'[,\.!\?]+', ' ', norm).strip()
        clean_ack_no_voc = re.sub(r'(?<![\u0900-\u097F])(?:सर|मॅडम|दादा|भावा|भाऊ|मित्र|मित्रा|यार|भाई|sir|madam)(?![\u0900-\u097F])', '', clean_ack).strip()
        ack_words = {"हो", "होय", "बरं", "ठीक", "आहे", "ओके", "ok", "okay", "yes", "yeah", "sure", "ha", "haa", "haan", "theek", "hai", "accha", "अच्छा"}
        if clean_ack_no_voc and all(w in ack_words for w in clean_ack_no_voc.split()):
            return "acknowledgment"

        # 2A-2. Polite Negation (e.g. "नाही.", "नाही सर", "नको", "no", "nahin")
        neg_words = {"नाही", "नको", "नाहीच", "no", "nope", "nahi", "nahin"}
        if clean_ack_no_voc and all(w in neg_words for w in clean_ack_no_voc.split()):
            return "negation"

        # 2A-3. Conversation Memory Recall / Query Previous Discussion
        recall_patterns = [
            r'(?:याद\s+है|याद\s+आया|याद\s+रखते)',
            r'(?:पिछली|पहले\s+की)\s*बातचीत',
            r'(?:कौन\s+सी\s+बस\s+(?:के\s+बारे\s+में\s+)?(?:पूछी|पूछा))',
            r'(?:पहले|रिसेंटली|अभी\s*अभी)\s*(?:मैंने\s+)?(?:एक\s+)?बस\s*(?:के\s+बारे\s+में\s+)?पूछा',
            r'(?:आठवतंय\s+का|आठवते\s+का|लक्षात\s+आहे\s+का)',
            r'(?:आधी\s+विचारलेली\s+बस|कोणती\s+बस\s+विचारली|काय\s+विचारलं|काय\s+विचारले)',
            r'(?:मागची|मागील|आधीची|मगाशी\s+विचारलेली|मगाचची)\s+बस',
            r'(?:बस\s+कोणती\s+विचारली|कोणती\s+विचारली|मागची\s+बस\s+कोणती)',
            r'(?:तू\s+काय\s+सांगितलं|तुला\s+काय\s+विचारलं|तुम्हाला\s+काय\s+विचारलं)',
            r'\b(?:do\s+you\s+remember|what\s+did\s+i\s+ask|which\s+bus\s+did\s+i\s+ask|last\s+bus\s+i\s+asked)\b'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in recall_patterns):
            return "conversation_recall"

        # 2B. Helpline / Lost & Found / Customer Care / Complaints / Permission Disputes
        helpline_patterns = [
            r'(?:तक्रार|कम्प्लेंट|complaint|\btakra?r\b|\bshikayat\b)',
            r'(?:सामान|बॅग|पिशवी|पर्स|फोन|पाकीट|पाकिट|वस्तू|वस्तु|मोबाईल|मोबाइल|लॅपटॉप|चावी).*?(?:विसरली|विसरलो|विसरले|विसरला|विसरलं|विसरल|हरवलं|हरवले|हरवली|हरवला|राहिला|राहिली|राहिलं|गहाळ|सापडली|चोरी|छूट\s*गया|छूट\s*गई|रह\s*गया|रह\s*गई)',
            r'\b(?:saman|bag|purse|phone|mobile|wallet|pakit|chavi|laptop|vastu|paise)\b.*?\b(?:haravl[aei]|visarl[aeio]|rahil[aei]|kho\s*gay[aei]|chhoot\s*gay[aei]|chori)\b',
            r'(?:बॅग|सामान|मोबाइल|मोबाईल|फोन|पर्स|पाकीट|\bbag\b|\bmobile\b|\bphone\b|\bwallet\b|\bpurse\b|\bsaman\b).*?\b(?:bas|bus)\s*(?:madhe|me|mein)\s*rahil[aei]?\b',
            r'\b(?:lost\s*(?:bag|item|phone|mobile|wallet|purse|luggage|property)|lost\s*and\s*found)\b',
            r'(?:परमिशन|परवानगी|अलाऊड)\s*(?:नाही|नसते|नसतो|नहीं)',
            r'(?:बदलता|चेंज\s*करता|परत\s*करता)\s*(?:येत\s*नाही|नाही|नहीं)',
            r'\b(?:not\s*allowed|no\s*permission|permission\s*nahi|badalne\s*ki\s*permission|refund\s*nahi)\b',
            r'(?:जास्त\s*पैसे|जास्त\s*भाडे|ओव्हरचार्ज|overcharge|double\s*charge|पैसे\s*कट\s*(?:झाले|झाला|हो\s*गए)|पैसे\s*वाया|टिकट\s*नहीं\s*मिला|तिकीट\s*(?:मिळाले|आले)\s*नाही|खूप\s*उशीर\s*झाला|उशीर\s*झाला|बस\s*बंद\s*पाडली)',
            r'(?:कस्टमर\s*केअर|हेल्पलाइन|helpline|customer\s*care|control\s*room|कंट्रोल\s*रूम)',
            r'(?:फोन\s*नंबर|संपर्क\s*क्रमांक|contact\s*number)',
            r'\b1800\s*233\s*0088\b'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in helpline_patterns):
            return "helpline_complaint"

        # 2B-1. Pending Complaint Bus-Number Follow-up (e.g., after "कृपया बस क्रमांक सांगा." -> "201." or "बस क्रमांक 201")
        if getattr(ctx, "pending_complaint_bus", False):
            cand_bus = self._extract_route_number(text)
            has_other_transit_intent = any(w in norm for w in [
                "कधी", "किती", "कोठे", "कुठे", "वेळ", "टाइम", "थांबे", "स्टॉप", "भाडे", "भाडं", "तिकीट", "तिकिट",
                "पास", "रूट सांगा", "मार्ग सांगा", "timing", "time", "timetable", "fare", "ticket", "pass",
                "stops", "kab", "kahan", "kitna", "kiraya", "kadhi", "tikit", "bhade", "route info", "jato", "jate"
            ])
            if cand_bus and not has_other_transit_intent and not self._extract_origin_destination(text):
                ctx.metadata["complaint_bus_candidate"] = cand_bus
                return "helpline_complaint"

        # 2B-1. Human Operator Escalation Intent
        operator_patterns = [
            r'(?:माणूस|माणसाशी|माणसाला|ऑपरेटर|ऑपरेटरशी)',
            r'\b(?:human\s*(?:operator|agent|executive|representative|support)|connect\s*(?:me\s*)?to\s*(?:a\s*)?human|speak\s*to\s*(?:a\s*)?human)\b',
            r'\b(?:operator|live\s*agent|customer\s*care\s*executive)\b'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in operator_patterns):
            return "human_escalation"

        # 2C. Digital Payment Modes & UPI (PhonePe, GPay, Chalo Card)
        payment_patterns = [
            r'\b(?:phonepe|gpay|google\s*pay|paytm|upi|qr|qr\s*code)\b',
            r'(?:फोनपे|गुगल\s*पे|पेटीएम|कॅशलेस|डिजिटल\s*पेमेंट|ऑनलाइन\s*पेमेंट|क्युआर\s*कोड)',
            r'(?:चलो\s*कार्ड|स्मार्ट\s*कार्ड|chalo\s*card|smart\s*card)',
            r'(?:पेमेंट\s*कसे|पैसे\s*कसे\s*द्यायचे|ऑनलाइन\s*पैसे|कॅश\s*द्यावी\s*लागते)'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in payment_patterns):
            return "payment_modes"

        # 2D. Luggage / Baggage Rules
        luggage_patterns = [
            r'\b(?:luggage|baggage)\b',
            r'(?:सामान|सामानाचे|सामानासाठी|लगेज)\s*(?:भाडे|तिकीट|शुल्क|चार्ज|नियम|पैसे|लागेल|किती|वेगळे|नेऊ)?',
            r'(?:बॅगचे|लगेजचे)\s*(?:भाडे|तिकीट|शुल्क|चार्ज|पैसे|लागेल|किती|वेगळे)',
            r'(?:लगेज\s*अलाऊड|सामान\s*नेऊ\s*शकतो|मोठी\s*बॅग)'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in luggage_patterns):
            return "luggage"

        # 2E. Senior Citizen Concession
        senior_patterns = [
            r'(?:ज्येष्ठ\s*नागरिक|ज्येष्ठांसाठी|वयस्कर|बुजुर्ग|senior\s*citizen|वृद्ध|६५\s*वर्षे|65\s*years?)'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in senior_patterns):
            return "senior_citizen"

        # 2F. Divyang / Disabled Concession
        divyang_patterns = [
            r'(?:दिव्यांग|दिव्यांगांसाठी|अपंग|अपंगांसाठी|विकलांग|handicapped|disabled|disability|udid|अंध|ब्लाइंड)'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in divyang_patterns):
            return "divyang"

        # 2G. Operating Hours & Night Bus
        service_hours_patterns = [
            r'(?:रात्री\s*(?:किती\s*वाजेपर्यंत|उशिरापर्यंत|१२|12)|मध्यरात्री|पहाटे\s*कधी|पहाटेची\s*बस|सकाळी\s*कधी\s*सुरू|सकाळी\s*कधी\s*सुरु)',
            r'(?:operating\s*hours|service\s*hours|night\s*bus|late\s*night\s*bus)',
            r'(?:किती\s*वाजेपर्यंत\s*(?:चालू|सुरू|उपलब्ध|धावतात|चालतात))',
            r'(?:शेवटची\s*वेळ|last\s*timing)'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in service_hours_patterns):
            return "service_hours"

        # 2H. Station Difference (Old CBS vs New CBS / Thakkar Bazaar)
        station_diff_patterns = [
            r'(?:नवीन\s*सीबीएस|नवा\s*सीबीएस|new\s*cbs)\s*(?:आणि|व|and|vs|versus)?\s*(?:जुने\s*सीबीएस|जुना\s*सीबीएस|जुन्या\s*सीबीएस|जुनं\s*सीबीएस|old\s*cbs)',
            r'(?:जुने\s*सीबीएस|जुना\s*सीबीएस|जुन्या\s*सीबीएस|जुनं\s*सीबीएस|old\s*cbs)\s*(?:आणि|व|and|vs|versus)?\s*(?:नवीन\s*सीबीएस|नवा\s*सीबीएस|new\s*cbs)',
            r'(?:ठक्कर\s*बाजार|thakkar\s*bazaar)\s*(?:आणि|व|and|vs|सीबीएस|cbs)',
            r'(?:सीबीएस|cbs)\s*(?:आणि|व|and|vs)\s*(?:ठक्कर\s*बाजार|thakkar\s*bazaar)',
            r'(?:नवीन\s*सीबीएस|new\s*cbs|ठक्कर\s*बाजार|thakkar\s*bazaar).*?(?:फरक|difference)',
            r'(?:सीबीएस).*?(?:फरक|difference)',
            r'(?:एसटी\s*स्टँड\s*कुठे|st\s*stand|एसटी\s*बस\s*कुठून)'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in station_diff_patterns):
            return "station_difference"

        # 2B. Number Pronunciation Preference (e.g. 'आकडे मराठीत बोल', 'संख्या मराठीत सांगा', 'speak numbers in english')
        num_pronounce_patterns = [
            r'(?:आकडे|संख्या|अंक|नंबर|numbers?|digits?)\s+(?:मराठीत?|हिंदीत?|इंग्रजीत?|marathi|hindi|english|मराठी|हिंदी|इंग्लिश|इंग्रजी)',
            r'(?:मराठीत?|हिंदीत?|इंग्रजीत?|marathi|hindi|english)\s+(?:आकडे|संख्या|अंक|नंबर|numbers?|digits?)',
            r'(?:speak|tell|say|pronounce)\s+(?:numbers?|digits?)\s+(?:in\s+)?(?:marathi|hindi|english)',
            r'(?:speak|tell|say)\s+in\s+(?:marathi|hindi|english)\s+(?:numbers?|digits?)',
            r'\b(?:आकडे|संख्या|अंक|नंबर)\s*(?:मराठीत|हिंदीत|इंग्रजीत|मराठी\s*मध्ये|हिंदी\s*मध्ये|इंग्रजी\s*मध्ये)\b'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in num_pronounce_patterns):
            return "number_pronunciation_preference"

        # 2J. Language Switch Intent already checked via _detect_language_switch_intent above

        # Genuine Bus Pass Queries (evaluated BEFORE OD search so 'मला मासिक बस पास पाहिजे' is never parsed as OD)
        if self.is_genuine_bus_pass_query(norm):
            return "fare"

        # 3. Route Search for Explicit Origin-Destination Pairs (Takes precedence over landmark/hospital keywords & location)
        parsed_od = self._extract_origin_destination(norm)
        if parsed_od is not None:
            # If the user specifically asked for FARE between this origin and destination
            if any(w in norm for w in ["भाडं", "भाडे", "तिकीट", "तिकिट", "किराया", "टिकट", "fare", "ticket", "cost", "price"]):
                return "fare"
            return "route_search"

        # 4. Location Declaration (e.g., 'मी KBT Circle जवळ आहे', 'I am at CBS', 'मी आता केबीटी सर्कलजवळ उभा आहे', 'माझे करंट लोकेशन केबीटी सर्कल आहे')
        loc_standing_markers = [
            "उभा आहे", "उभी आहे", "उभे आहे", "उभा", "थांबलो आहे", "थांबलो", "थांबले", "थांबला",
            "खड़ा हूँ", "खड़े हैं", "खड़ा है", "रुका हूँ", "रुके हैं",
            "standing at", "standing", "waiting at", "currently at"
        ]
        loc_keywords = [
            "करंट लोकेशन", "current location", "माझं लोकेशन", "माझे लोकेशन", "माझा लोकेशन",
            "मेरा लोकेशन", "हमारा लोकेशन", "my location"
        ]
        is_loc_phrase = any(k in norm for k in loc_keywords) or any(m in norm for m in loc_standing_markers)

        loc_patterns = [
            r'(?:मी|आम्ही|आपण)\s+([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:जवळ|येथे|इथे|वर|पाशी|मध्ये|ला)\s*(?:उभा|उभी|उभे|थांबलो|थांबले|थांबला)?\s*(?:आहे|आहोत|हाय|फक्त)',
            r'i(?:\x27m|m|\s+am)\s+(?:currently\s+|now\s+)?(?:standing\s+|waiting\s+)?(?:at|near|around|in|on)\s+([a-zA-Z0-9\s]+)',
            r'(?:मैं|हम)\s+(?:अभी\s+)?([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:के\s+पास|पर|में|पे)\s*(?:खड़ा|खड़ी|खड़े|रुका|रुकी)?\s*(?:हूँ|हैं|है)'
        ]
        if is_loc_phrase or any(re.search(pat, norm, re.IGNORECASE) for pat in loc_patterns):
            resolved_test = route_engine.resolve_place(norm)
            if resolved_test.matched_station_ids or is_loc_phrase:
                return "location_declaration"

        # 5. Hospital Intents (Disambiguated into 4 distinct types)
        hosp_keywords = [
            "hospital", "hospitals", "रुग्णालय", "रुग्णालये", "दवाखाना", "हॉस्पिटल", "clinic", "dispensary",
            "सिव्हिल", "civil", "esi", "बायको", "bytco", "namco", "नामको", "अपोलो", "apollo",
            "wockhardt", "व्हॉकहार्ट", "ashoka", "अशोका", "sushrut", "सुश्रुत", "धोंडी", "dhariwal", "nagji", "नागजी"
        ]
        is_hosp_term = any(w in norm for w in hosp_keywords)

        if is_hosp_term:
            # 5A. Hospital Distance (Check distance FIRST so 'किती लांब' / 'how far' matches distance, not count)
            if any(w in norm for w in ["लांब", "अंतर", "distance", "how far", "दूर", "दूरी"]):
                return "hospital_distance"

            # 5B. Nearby Hospital
            if any(w in norm for w in ["जवळचे", "जवळचा", "जवळचं", "जवळ", "nearby", "nearest", "closest", "नज़दीकी", "पास का", "पास में"]):
                return "nearby_hospital"

            # 5C. Hospital Count
            if any(w in norm for w in ["किती", "how many", "total", "संख्या", "count", "number of", "कितने", "टोटल", "सगळे", "एकूण"]):
                return "hospital_count"

            # 5D. Hospital Navigation
            return "hospital_navigation"

        # Follow-up hospital navigation when a hospital is already in context
        if ctx.selected_hospital_id and any(w in norm for w in [
            "कसं जाऊ", "तिथे कसं", "जाण्यासाठी", "मार्ग काय", "how to go", "how to reach", "directions", "जाना है"
        ]):
            return "hospital_navigation"

        # 5E. Route Confirmation Query (e.g. 'ही बस केबीटी सर्कलवरून पण जाते ना?', 'Does this bus go through KBT Circle?', 'Kya ye bus KBT Circle se jaati hai?')
        conf_patterns = [
            r'\b(?:does\s+(?:this|the)\s+bus|will\s+this\s+bus|is\s+this\s+bus)\s+(?:also\s+)?(?:go\s+through|pass\s+through|stop\s+at|serve|go\s+to|reach|cover)\b',
            r'(?:ही\s+बस|ही\s+गाडी|हा\s+मार्ग|या\s+बसने)\s+.+?\s*(?:वरून|हून|मधून|ला|कडे|तिथून)?\s*(?:पण\s+)?(?:जाते\s+का|जाते\s+ना|जाईल\s+का|थांबते\s+का|थांबते\s+ना|येते\s+का|जाणार\s+का)',
            r'.+?\s*(?:वरून|हून|मधून)\s*(?:पण\s+)?(?:जाते\s+का|जाते\s+ना|जाईल\s+का|थांबते\s+का|थांबते\s+ना)',
            r'(?:क्या\s+यह\s+बस|क्या\s+ये\s+बस|ये\s+बस|यह\s+बस)\s+.+?\s*(?:से|पर|तक)?\s*(?:भी\s+)?(?:होकर\s+)?(?:जाती\s+है\s+क्या|जाती\s+है\s+ना|रुकती\s+है\s+क्या|रुकती\s+है\s+ना|जाएगी\s+क्या)',
            r'\b(?:ye\s+bus|yeh\s+bus|hi\s+bus)\s+.+?\s*(?:se|varun|houn|la)?\s*(?:pan\s+)?(?:jaati\s+hai|jaate\s+ka|jaate\s+na|jaayegi\s+kya|rukegi\s+kya)\b'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in conf_patterns):
            return "route_confirmation"

        # 5F. Travel Duration & ETA Intent (e.g. '१२ ची बस नाशिक रोडला किती वाजता पोहोचेल?', 'किती वेळ लागेल?')
        eta_patterns = [
            r'(?:किती\s*वाजता|कधी|केव्हा|किती\s*वेळात?|कब|कितने\s*बजे).*?(?:पोहोचेल|पोचवेल|पोहोचणार|पोचणार|पोहोचू|जाईल|पहुंचेगी|पहुंचाएगी)',
            r'(?:पोहोचायला|पोचायला|जायला|पहुंचने\s*में).*?(?:किती\s*(?:वेळ|मिनिटे|तास)|कितना\s*समय)',
            r'(?:किती\s*(?:वेळ|मिनिटे|तास)\s*लागेल|किती\s*वेळ\s*लागतो|कितना\s*समय\s*लगेगा)',
            r'\b(?:how\s+long|travel\s+time|duration|when\s+will\s+(?:it|the\s+bus)\s+reach|what\s+time\s+will\s+(?:it|the\s+bus)\s+reach)\b'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in eta_patterns):
            return "travel_duration_eta"

        # 5G. Fare / Bus Pass Query (Strict Unicode-aware & genuine bus pass verification)
        # Evaluated BEFORE single destination extraction so queries like 'एक दिवसाचा पास काढायचा आहे मला'
        # are never hijacked as destination route searches
        is_genuine_pass = self.is_genuine_bus_pass_query(norm)
        tokens = set(re.findall(r'[a-zA-Z0-9\u0900-\u097F]+', norm))
        has_fare_token = any(tok in tokens for tok in [
            "भाडं", "भाडे", "तिकीट", "तिकिट", "किराया", "टिकट", "fare", "ticket", "cost", "price",
            "सवलत", "सवलती", "मुलाचे", "मुलांचे", "बालक", "tikit", "bhade", "bhad", "kiraya", "savlat", "choot"
        ])
        has_pass_app = any(w in norm for w in [
            "अप्लाय", "कसं अप्लाय", "कसे अप्लाय", "कसा काढायचा", "कशी काढायची", "apply", "how to apply", "application", "अर्ज",
            "कुठून", "कुठे", "काढू", "कसा काढू", "कुठून काढू", "कुठे मिळेल", "कुठून मिळतो", "कुठे काढायचा", "कंडक्टर", "काउंटर"
        ]) and (ctx.last_intent == "fare" or "पास" in tokens or "pass" in tokens)
        has_pass_followup = ctx.last_intent == "fare" and any(w in norm for w in ["कुठून", "कसा", "कुठे", "काढू", "मिळेल", "कंडक्टर", "माहिती दे", "सांग"])

        if is_genuine_pass or has_fare_token or has_pass_app or has_pass_followup:
            return "fare"

        if self._extract_single_destination(norm) is not None:
            return "route_search"

        # 6. Timetable / Schedule Query (e.g. 'रूट 201 ची वेळ काय आहे', 'वेळापत्रक', 'timetable')
        timetable_patterns = [
            r'वेळापत्रक', r'टाइमटेबल', r'timetable', r'schedule', r'पहिली\s*बस', r'शेवटची\s*बस', r'first\s*bus', r'last\s*bus',
            r'(?:रूट|मार्ग|बस)\s*[0-9०-९]+.*?(?:वेळ|टाइम|timing)'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in timetable_patterns) or any(w in norm for w in [
            "वेळापत्रक", "टाइमटेबल", "timetable", "schedule", "पहिली बस", "शेवटची बस", "सकाळची बस", "संध्याकाळची बस", "first bus", "last bus"
        ]):
            return "timetable"

        # 7. Next Bus Query
        next_bus_patterns = [
            r'\b(?:next\s*bus|पुढची\s*बस|पुढील\s*बस|अगली\s*बस|when\s*is\s*the\s*next)\b',
            r'(?:पुढच(?:ी|ा|े|्या)|पुढील|next|अगली)\s*(?:बस|गाडी|गाड़ी)',
            r'\b(?:time\s*kay|टाइम\s*काय|timing\s*kay)\b',
            r'(?:बस|गाडी|गाड़ी)?.*?(?:कधी\s*आहे|केव्हा\s*आहे|केव्हाय|कधी\s*येईल|केव्हा\s*येईल|कधी\s*निघेल|केव्हा\s*सुटेल|कधी\s*हाय|केव्हा\s*हाय)'
        ]
        has_active_transit = bool(ctx.selected_rno or ctx.origin or ctx.last_transfer_routes or ctx.last_direct_routes)
        has_time_term = any(w in norm for w in [
            "किती वाजता", "कधी आहे", "कधी", "केव्हा आहे", "केव्हा", "केव्हाय", "केंव्हा",
            "कब है", "कब आएगी", "timing", "टाइमिंग", "टाइम"
        ])
        if any(re.search(pat, norm, re.IGNORECASE) for pat in next_bus_patterns) or (
            has_time_term and (has_active_transit or any(b in norm for b in ["बस", "गाडी", "गाड़ी", "रूट", "route"]))
        ):
            return "next_bus"

        # 9. Stops of a route
        if any(w in norm for w in ["थांबे", "थांबा", "स्टॉप", "stops"]):
            return "stops"

        # 10. Greetings
        if any(re.search(rf'(?:^|\s){re.escape(w)}(?:[\s\?\.!,]|$)', norm, re.IGNORECASE) for w in ["hello", "hi", "namaste", "नमस्कार", "नमस्ते", "हॅलो", "हेलो", "का हाल", "प्रणाम", "सुप्रभात"]):
            return "greeting"

        # 10B. Explicit Out-of-Domain Non-Transit Inquiries (Polite Scope Boundary)
        ood_patterns = [
            r'(?:पिझ्झा|pizza|बर्गर|burger|जेवण|order\s*food)',
            r'(?:क्रिकेट|मॅच|cricket|match|स्कोअर|score)',
            r'(?:पाऊस\s*(?:पडेल|आहे\s*का|कधी|होईल)|हवामान|weather|rain|तापमान|temperature)',
            r'(?:चित्रपट|सिनेमा|movie|cinema|गाणे|song|गाणी)',
            r'(?:राजकारण|निवडणूक|politics|election)'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in ood_patterns):
            return "out_of_domain"

        # 11. Check transit relevance / ambient noise filtering (Eliminates off-domain background noise)
        if not self.is_transit_relevant(norm, ctx=ctx):
            return "ambient_noise"

        # 12. Route Search Fallback when place aliases are combined with travel prepositions
        route_preps = [
            r'वरून', r'हून', r'कडून', r'\bto\b', r'\bfrom\b', r'ला\s+जायचं', r'जाणे',
            r'(?<![\u0900-\u097F])(?:से|तक)(?![\u0900-\u097F])',
            r'(?<![\u0900-\u097F])ते(?![\u0900-\u097F])'
        ]
        if any(re.search(pat, norm, re.IGNORECASE) for pat in route_preps):
            return "route_search"

        return "general"

    def _handle_route_search(
        self,
        ctx: SessionTransitContext,
        orig_raw: str,
        dest_raw: str,
        lang: str = "mr-IN",
        user_text: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Executes complete Origin-Destination transit pathfinding, updates session context,
        and returns structured response with all eligible routes.
        """
        # Reset previous active journey state before evaluating new query
        ctx.origin = orig_raw
        ctx.destination = dest_raw
        ctx.origin_display = None
        ctx.destination_display = None
        ctx.selected_route_id = None
        ctx.selected_rno = None
        ctx.selected_route_name = None
        ctx.boarding_stop_id = None
        ctx.boarding_stop_name = None
        ctx.alighting_stop_id = None
        ctx.alighting_stop_name = None
        ctx.last_direct_routes = []
        ctx.last_transfer_routes = []
        ctx.last_fare_estimate = None
        ctx.last_timetable_response = None

        # Extract target departure time if user specified time in text
        dep_time = None
        if user_text:
            from backend.app.services.route_engine import parse_natural_departure_time
            from backend.app.services.transit_graph import format_minutes_to_time
            dep_m = parse_natural_departure_time(user_text)
            if dep_m is not None:
                dep_time = format_minutes_to_time(dep_m)

        # Complete Route Discovery (direct, 1-transfer, 2-transfer)
        search_res = route_engine.search_routes(orig_raw, dest_raw, departure_time=dep_time, limit_direct=None)

        if search_res.success and search_res.direct_routes:
            top_r = search_res.direct_routes[0]
            # Update Context
            ctx.origin_display = search_res.origin.display_name
            ctx.destination_display = search_res.destination.display_name
            ctx.selected_route_id = top_r.route_id
            ctx.selected_rno = top_r.rno
            ctx.selected_route_name = top_r.route_name
            ctx.boarding_stop_id = top_r.boarding_stop.station_id
            ctx.boarding_stop_name = top_r.boarding_stop.name
            ctx.alighting_stop_id = top_r.alighting_stop.station_id
            ctx.alighting_stop_name = top_r.alighting_stop.name
            # Keep ALL direct routes in context and map payload
            ctx.last_direct_routes = [r.model_dump() for r in search_res.direct_routes]
            ctx.last_fare_estimate = search_res.fare_estimate
            ctx.route_search_completed = True

            # P1.1 Layer 2: Voice Presentation
            all_rnos = [r.rno for r in search_res.direct_routes]
            top_rnos = all_rnos[:3]
            rnos_spoken = ", ".join(top_rnos)
            rem = len(all_rnos) - len(top_rnos)
            more_mr = f" (आणि इतर {rem} पर्याय उपलब्ध आहेत)" if rem > 0 else ""
            more_hi = f" (और अन्य {rem} विकल्प उपलब्ध हैं)" if rem > 0 else ""
            more_en = f" (and {rem} more options available)" if rem > 0 else ""

            b_stop_mr = stops_registry.get_localized_station_name(top_r.boarding_stop.station_id, "mr-IN")
            a_stop_mr = stops_registry.get_localized_station_name(top_r.alighting_stop.station_id, "mr-IN")
            b_stop_hi = stops_registry.get_localized_station_name(top_r.boarding_stop.station_id, "hi-IN")
            a_stop_hi = stops_registry.get_localized_station_name(top_r.alighting_stop.station_id, "hi-IN")
            b_stop_en = top_r.boarding_stop.name
            a_stop_en = top_r.alighting_stop.name

            orig_disp_mr = search_res.origin.display_name_mr or ctx.origin_display
            dest_disp_mr = search_res.destination.display_name_mr or ctx.destination_display
            orig_disp_hi = search_res.origin.display_name_mr or ctx.origin_display
            dest_disp_hi = search_res.destination.display_name_mr or ctx.destination_display
            orig_disp_en = search_res.origin.display_name_en or ctx.origin_display
            dest_disp_en = search_res.destination.display_name_en or ctx.destination_display

            n_stops = top_r.intermediate_stops_count
            dist = top_r.distance_km
            fare_breakdown = search_res.fare_estimate.get("fare_breakdown") if search_res.fare_estimate else None
            fare_mr = fare_service.format_fare_message(fare_breakdown, lang="mr-IN") if fare_breakdown else f"भाडे ₹{search_res.fare_estimate.get('single_fare_inr', 20)}"
            fare_hi = fare_service.format_fare_message(fare_breakdown, lang="hi-IN") if fare_breakdown else f"किराया ₹{search_res.fare_estimate.get('single_fare_inr', 20)}"
            fare_en = fare_service.format_fare_message(fare_breakdown, lang="en-IN") if fare_breakdown else f"fare ₹{search_res.fare_estimate.get('single_fare_inr', 20)}"

            time_est_mr = " (हा थांब्यावरील वेळ अंदाजित आहे; अधिकृत थांबा-स्तरीय वेळ उपलब्ध नाही.)"
            time_est_hi = " (यह समय अनुमानित है; इस स्टॉप का आधिकारिक समय उपलब्ध नहीं है।)"
            time_est_en = " (This is an estimated stop arrival time, not an official scheduled stop time.)"

            clean_hdr_orig_mr = re.sub(r'\s*\([^)]*\)', '', orig_disp_mr).strip() or orig_disp_mr
            clean_hdr_orig_en = re.sub(r'\s*\([^)]*\)', '', ctx.origin_display).strip() if ctx.origin_display else ""
            orig_hdr_mr = f"{clean_hdr_orig_mr} ({clean_hdr_orig_en})" if clean_hdr_orig_mr and clean_hdr_orig_en and clean_hdr_orig_mr.lower() != clean_hdr_orig_en.lower() else (clean_hdr_orig_mr or clean_hdr_orig_en)

            clean_hdr_dest_mr = re.sub(r'\s*\([^)]*\)', '', dest_disp_mr).strip() or dest_disp_mr
            clean_hdr_dest_en = re.sub(r'\s*\([^)]*\)', '', ctx.destination_display).strip() if ctx.destination_display else ""
            dest_hdr_mr = f"{clean_hdr_dest_mr} ({clean_hdr_dest_en})" if clean_hdr_dest_mr and clean_hdr_dest_en and clean_hdr_dest_mr.lower() != clean_hdr_dest_en.lower() else (clean_hdr_dest_mr or clean_hdr_dest_en)

            clean_hdr_orig_hi = re.sub(r'\s*\([^)]*\)', '', orig_disp_hi).strip() or orig_disp_hi
            orig_hdr_hi = f"{clean_hdr_orig_hi} ({clean_hdr_orig_en})" if clean_hdr_orig_hi and clean_hdr_orig_en and clean_hdr_orig_hi.lower() != clean_hdr_orig_en.lower() else (clean_hdr_orig_hi or clean_hdr_orig_en)

            clean_hdr_dest_hi = re.sub(r'\s*\([^)]*\)', '', dest_disp_hi).strip() or dest_disp_hi
            dest_hdr_hi = f"{clean_hdr_dest_hi} ({clean_hdr_dest_en})" if clean_hdr_dest_hi and clean_hdr_dest_en and clean_hdr_dest_hi.lower() != clean_hdr_dest_en.lower() else (clean_hdr_dest_hi or clean_hdr_dest_en)

            msg = {
                "mr-IN": f"{orig_hdr_mr} ते {dest_hdr_mr} दरम्यान थेट बस मार्ग: {rnos_spoken}{more_mr}. प्रमुख मार्ग {top_r.rno} ({top_r.route_name}) ने '{b_stop_mr}' वरून चढावे आणि '{a_stop_mr}' वर उतरावे ({n_stops} थांबे, {dist} किमी, {fare_mr}).{time_est_mr}",
                "hi-IN": f"{orig_hdr_hi} से {dest_hdr_hi} के लिए सीधी बसें: {rnos_spoken}{more_hi}। मुख्य रूट {top_r.rno} ({top_r.route_name}) से '{b_stop_hi}' से बैठें और '{a_stop_hi}' पर उतरें ({n_stops} स्टॉप, {dist} किमी, {fare_hi})।{time_est_hi}",
                "en-IN": f"Direct CityLinc routes between {ctx.origin_display} and {ctx.destination_display}: Routes {rnos_spoken}{more_en}. Take Route {top_r.rno} ({top_r.route_name}) boarding at '{b_stop_en}' and alighting at '{a_stop_en}' ({n_stops} stops, {dist} km, {fare_en}).{time_est_en}"
            }.get(lang, f"Take Route {top_r.rno} from {b_stop_mr} to {a_stop_mr}.")

            # Voice-First Concise Spoken Speech & Synchronized Chat (Crisp 1-2 sentences for commuter)
            clean_orig_mr = re.sub(r'\(.*?\)', '', orig_disp_mr).strip()
            clean_dest_mr = re.sub(r'\(.*?\)', '', dest_disp_mr).strip()
            clean_b_stop_mr = re.sub(r'\(.*?\)', '', b_stop_mr).strip()
            spoken_rnos_mr = " किंवा ".join(top_rnos[:2])
            fare_txt_mr = f", {fare_mr.strip(' ()')}" if fare_mr else ""
            speech_mr = f"{clean_orig_mr} ते {clean_dest_mr} थेट बस {spoken_rnos_mr} आहे. '{clean_b_stop_mr}' वरून चढा{fare_txt_mr}."

            clean_orig_hi = re.sub(r'\(.*?\)', '', orig_disp_hi).strip()
            clean_dest_hi = re.sub(r'\(.*?\)', '', dest_disp_hi).strip()
            clean_b_stop_hi = re.sub(r'\(.*?\)', '', b_stop_hi).strip()
            spoken_rnos_hi = " या ".join(top_rnos[:2])
            fare_txt_hi = f", {fare_hi.strip(' ()')}" if fare_hi else ""
            speech_hi = f"{clean_orig_hi} से {clean_dest_hi} सीधी बस {spoken_rnos_hi} है। '{clean_b_stop_hi}' से बैठें{fare_txt_hi}।"

            clean_orig_en = re.sub(r'\(.*?\)', '', orig_disp_en).strip()
            clean_dest_en = re.sub(r'\(.*?\)', '', dest_disp_en).strip()
            clean_b_stop_en = re.sub(r'\(.*?\)', '', b_stop_en).strip()
            spoken_rnos_en = " or ".join(top_rnos[:2])
            fare_txt_en = f", {fare_en.strip(' ()')}" if fare_en else ""
            speech_en = f"Direct bus {spoken_rnos_en} runs between {clean_orig_en} and {clean_dest_en}. Board at '{clean_b_stop_en}'{fare_txt_en}."

            spoken_msg = {
                "mr-IN": speech_mr,
                "hi-IN": speech_hi,
                "en-IN": speech_en
            }.get(lang, speech_mr)

            map_action = {
                "action": "highlight_journey",
                "route_id": top_r.route_id,
                "rno": top_r.rno,
                "route_name": top_r.route_name,
                "origin": {
                    "name": top_r.boarding_stop.name,
                    "lat": top_r.boarding_stop.lat,
                    "lon": top_r.boarding_stop.lon
                },
                "destination": {
                    "name": top_r.alighting_stop.name,
                    "lat": top_r.alighting_stop.lat,
                    "lon": top_r.alighting_stop.lon
                },
                "boarding_stop": top_r.boarding_stop.model_dump(),
                "alighting_stop": top_r.alighting_stop.model_dump(),
                "intermediate_stops": [s.model_dump() for s in top_r.intermediate_stops],
                "polyline": top_r.polyline,
                "direct_routes": [r.model_dump() for r in search_res.direct_routes],
                "all_rnos": all_rnos
            }

            return self._response(msg, "route_search", map_action=map_action, lang=lang, speech_text=spoken_msg, chat_text=spoken_msg)

        elif search_res.success and search_res.transfer_routes:
            tr = search_res.transfer_routes[0]
            ctx.origin_display = search_res.origin.display_name
            ctx.destination_display = search_res.destination.display_name
            ctx.selected_route_id = tr.leg1.route_id
            ctx.selected_rno = tr.leg1.rno
            ctx.selected_route_name = tr.leg1.route_name
            ctx.boarding_stop_id = tr.leg1.boarding_stop.station_id
            ctx.boarding_stop_name = tr.leg1.boarding_stop.name
            ctx.alighting_stop_id = tr.leg2.alighting_stop.station_id
            ctx.alighting_stop_name = tr.leg2.alighting_stop.name
            ctx.last_transfer_routes = [t.model_dump() for t in search_res.transfer_routes]
            ctx.last_fare_estimate = search_res.fare_estimate

            if not tr.is_timetable_feasible:
                msg = {
                    "mr-IN": f"{search_res.origin.display_name} ते {search_res.destination.display_name} साठी {tr.interchange_hub_mr} येथे जोडणी मार्ग (मार्ग {tr.leg1.rno} -> {tr.leg2.rno}) आहे, परंतु निवडलेल्या वेळेनुसार जोडणी बस वेळापत्रकात उपलब्ध नाही.",
                    "hi-IN": f"{search_res.origin.display_name} से {search_res.destination.display_name} के लिए {tr.interchange_hub} पर कनेक्टिंग रूट (रूट {tr.leg1.rno} -> {tr.leg2.rno}) है, लेकिन चयनित समय पर कनेक्टिंग बस उपलब्ध नहीं है।",
                    "en-IN": f"Transfer available at {tr.interchange_hub} (Route {tr.leg1.rno} -> {tr.leg2.rno}), but connection is not viable at the requested departure time due to timetable schedule."
                }.get(lang, "Transfer infeasible at selected time.")
                return self._response(msg, "route_search", lang=lang)

            time_est_mr = " (हा थांब्यावरील वेळ अंदाजित आहे; अधिकृत थांबा-स्तरीय वेळ उपलब्ध नाही.)"
            time_est_hi = " (यह समय अनुमानित है; इस स्टॉप का आधिकारिक समय उपलब्ध नहीं है।)"
            time_est_en = " (This is an estimated stop arrival time, not an official scheduled stop time.)"

            fare_breakdown = search_res.fare_estimate.get("fare_breakdown") if search_res.fare_estimate else None
            fare_mr = f" ({fare_service.format_fare_message(fare_breakdown, lang='mr-IN')})" if fare_breakdown else ""
            fare_hi = f" ({fare_service.format_fare_message(fare_breakdown, lang='hi-IN')})" if fare_breakdown else ""
            fare_en = f" ({fare_service.format_fare_message(fare_breakdown, lang='en-IN')})" if fare_breakdown else ""

            wait_str = f" (बस बदलण्यासाठी प्रतीक्षा: {tr.wait_time_mins} मिनिटे)" if tr.wait_time_mins else ""
            msg = {
                "mr-IN": f"{search_res.origin.display_name} ते {search_res.destination.display_name} थेट बस नाही. तुम्ही {tr.interchange_hub_mr} येथे बस बदलू शकता: प्रथम मार्ग {tr.leg1.rno} ने '{tr.transfer_stop_name}' ला जा, व तेथून मार्ग {tr.leg2.rno} ने '{tr.leg2.alighting_stop.name}' ला पोहोचा{wait_str}{fare_mr}.{time_est_mr}",
                "hi-IN": f"{search_res.origin.display_name} से {search_res.destination.display_name} के लिए सीधी बस नहीं है। आप {tr.interchange_hub} पर बस बदल सकते हैं: पहले रूट {tr.leg1.rno} से '{tr.transfer_stop_name}' जाएं, फिर रूट {tr.leg2.rno} लें{fare_hi}।{time_est_hi}",
                "en-IN": f"No direct route between {search_res.origin.display_name} and {search_res.destination.display_name}. Transfer at {tr.interchange_hub}: take Route {tr.leg1.rno} to '{tr.transfer_stop_name}', then transfer to Route {tr.leg2.rno}{fare_en}.{time_est_en}"
            }.get(lang, "Transfer route available.")

            clean_orig_mr = re.sub(r'\(.*?\)', '', search_res.origin.display_name_mr or search_res.origin.display_name).strip()
            clean_dest_mr = re.sub(r'\(.*?\)', '', search_res.destination.display_name_mr or search_res.destination.display_name).strip()
            clean_hub_mr = re.sub(r'\(.*?\)', '', tr.interchange_hub_mr or tr.interchange_hub).strip()
            fare_txt_mr = f", {fare_mr.strip(' ()')}" if fare_mr else ""
            spoken_tr_mr = f"{clean_orig_mr} ते {clean_dest_mr} थेट बस नाही. {clean_hub_mr} येथे बस बदला: आधी मार्ग {tr.leg1.rno}, नंतर मार्ग {tr.leg2.rno}{fare_txt_mr}."

            clean_orig_hi = re.sub(r'\(.*?\)', '', search_res.origin.display_name_mr or search_res.origin.display_name).strip()
            clean_dest_hi = re.sub(r'\(.*?\)', '', search_res.destination.display_name_mr or search_res.destination.display_name).strip()
            clean_hub_hi = re.sub(r'\(.*?\)', '', tr.interchange_hub).strip()
            fare_txt_hi = f", {fare_hi.strip(' ()')}" if fare_hi else ""
            spoken_tr_hi = f"{clean_orig_hi} से {clean_dest_hi} सीधी बस नहीं है। {clean_hub_hi} पर बस बदलें: पहले रूट {tr.leg1.rno}, फिर रूट {tr.leg2.rno}{fare_txt_hi}।"

            clean_orig_en = re.sub(r'\(.*?\)', '', search_res.origin.display_name).strip()
            clean_dest_en = re.sub(r'\(.*?\)', '', search_res.destination.display_name).strip()
            clean_hub_en = re.sub(r'\(.*?\)', '', tr.interchange_hub).strip()
            fare_txt_en = f", {fare_en.strip(' ()')}" if fare_en else ""
            spoken_tr_en = f"No direct route. Transfer at {clean_hub_en}: take Route {tr.leg1.rno}, then Route {tr.leg2.rno}{fare_txt_en}."

            spoken_tr = {
                "mr-IN": spoken_tr_mr,
                "hi-IN": spoken_tr_hi,
                "en-IN": spoken_tr_en
            }.get(lang, spoken_tr_mr)

            return self._response(msg, "route_search", lang=lang, speech_text=spoken_tr)

        elif search_res.success and search_res.multi_hop_journeys:
            pj = search_res.multi_hop_journeys[0]
            ctx.origin_display = search_res.origin.display_name
            ctx.destination_display = search_res.destination.display_name
            ctx.selected_route_id = pj.legs[0].route_id
            ctx.selected_rno = pj.legs[0].rno
            ctx.selected_route_name = pj.legs[0].route_name
            ctx.boarding_stop_id = pj.legs[0].boarding_stop.station_id
            ctx.boarding_stop_name = pj.legs[0].boarding_stop.name
            ctx.alighting_stop_id = pj.legs[-1].alighting_stop.station_id
            ctx.alighting_stop_name = pj.legs[-1].alighting_stop.name
            ctx.last_fare_estimate = search_res.fare_estimate

            time_est_mr = " (हा थांब्यावरील वेळ अंदाजित आहे; अधिकृत थांबा-स्तरीय वेळ उपलब्ध नाही.)"
            time_est_hi = " (यह समय अनुमानित है; इस स्टॉप का आधिकारिक समय उपलब्ध नहीं है।)"
            time_est_en = " (This is an estimated stop arrival time, not an official scheduled stop time.)"

            fare_breakdown = search_res.fare_estimate.get("fare_breakdown") if search_res.fare_estimate else None
            fare_mr = fare_service.format_fare_message(fare_breakdown, lang="mr-IN") if fare_breakdown else f"भाडे ₹{pj.total_fare_inr}"
            fare_hi = fare_service.format_fare_message(fare_breakdown, lang="hi-IN") if fare_breakdown else f"किराया ₹{pj.total_fare_inr}"
            fare_en = fare_service.format_fare_message(fare_breakdown, lang="en-IN") if fare_breakdown else f"fare ₹{pj.total_fare_inr}"

            if pj.transfers_count == 2 and len(pj.legs) >= 3:
                l1, l2, l3 = pj.legs[0], pj.legs[1], pj.legs[2]
                t1, t2 = pj.transfers[0], pj.transfers[1]
                msg = {
                    "mr-IN": f"{search_res.origin.display_name} ते {search_res.destination.display_name} दरम्यान २ बस बदलाव्या लागतील: प्रथम मार्ग {l1.rno} ने '{t1.interchange_hub_mr}' येथे जा, तेथून मार्ग {l2.rno} ने '{t2.interchange_hub_mr}' येथे जा, आणि अंतिम मार्ग {l3.rno} ने '{l3.alighting_stop.name}' ला पोहोचा (एकूण वेळ अंदाजे {pj.total_duration_mins} मिनिटे, {fare_mr}).{time_est_mr}",
                    "hi-IN": f"{search_res.origin.display_name} से {search_res.destination.display_name} के लिए 2 बसें बदलनी होंगी: पहले रूट {l1.rno} से '{t1.interchange_hub}' जाएं, फिर रूट {l2.rno} से '{t2.interchange_hub}' जाएं, और अंतिम रूट {l3.rno} से पहुंचे (कुल समय {pj.total_duration_mins} मिनट, {fare_hi})।{time_est_hi}",
                    "en-IN": f"Journey between {search_res.origin.display_name} and {search_res.destination.display_name} requires 2 transfers: take Route {l1.rno} to {t1.interchange_hub}, transfer to Route {l2.rno} to {t2.interchange_hub}, and take Route {l3.rno} to '{l3.alighting_stop.name}' (total duration ~{pj.total_duration_mins} mins, {fare_en}).{time_est_en}"
                }.get(lang, pj.summary_text_en)
                return self._response(msg, "route_search", lang=lang)

            elif pj.transfers_count == 3 and len(pj.legs) >= 4:
                l1, l2, l3, l4 = pj.legs[0], pj.legs[1], pj.legs[2], pj.legs[3]
                t1, t2, t3 = pj.transfers[0], pj.transfers[1], pj.transfers[2]
                msg = {
                    "mr-IN": f"{search_res.origin.display_name} ते {search_res.destination.display_name} दरम्यान ३ बस बदलाव्या लागतील: प्रथम मार्ग {l1.rno} ने '{t1.interchange_hub_mr}' येथे जा, तेथून मार्ग {l2.rno} ने '{t2.interchange_hub_mr}' येथे, नंतर मार्ग {l3.rno} ने '{t3.interchange_hub_mr}' येथे, आणि अंतिम मार्ग {l4.rno} ने '{l4.alighting_stop.name}' ला पोहोचा (एकूण वेळ अंदाजे {pj.total_duration_mins} मिनिटे, {fare_mr}).{time_est_mr}",
                    "hi-IN": f"{search_res.origin.display_name} से {search_res.destination.display_name} के लिए 3 बसें बदलनी होंगी: पहले रूट {l1.rno} से '{t1.interchange_hub}' जाएं, फिर रूट {l2.rno} से '{t2.interchange_hub}', फिर रूट {l3.rno} से '{t3.interchange_hub}', और अंतिम रूट {l4.rno} से '{l4.alighting_stop.name}' पहुंचे (कुल समय {pj.total_duration_mins} मिनट, {fare_hi})।{time_est_hi}",
                    "en-IN": f"Journey between {search_res.origin.display_name} and {search_res.destination.display_name} requires 3 transfers: take Route {l1.rno} to {t1.interchange_hub}, Route {l2.rno} to {t2.interchange_hub}, Route {l3.rno} to {t3.interchange_hub}, and Route {l4.rno} to '{l4.alighting_stop.name}' (total duration ~{pj.total_duration_mins} mins, {fare_en}).{time_est_en}"
                }.get(lang, pj.summary_text_en)
                return self._response(msg, "route_search", lang=lang)

            else:
                msg = {
                    "mr-IN": f"{pj.summary_text_mr} ({fare_mr}).{time_est_mr}",
                    "hi-IN": f"{pj.summary_text_hi} ({fare_hi}).{time_est_hi}",
                    "en-IN": f"{pj.summary_text_en} ({fare_en}).{time_est_en}"
                }.get(lang, pj.summary_text_en)
                return self._response(msg, "route_search", lang=lang)

        else:
            # Route unserviceable or unresolvable destination: clear invalid destination so caller is not trapped in an acknowledgment loop
            if not (search_res.destination and search_res.destination.matched_station_ids):
                ctx.destination = None
                ctx.destination_display = None
            else:
                ctx.destination_display = dest_raw

            if not (search_res.origin and search_res.origin.matched_station_ids):
                ctx.origin = None
                ctx.origin_display = None
            else:
                ctx.origin_display = orig_raw

            ctx.selected_route_id = None
            ctx.selected_rno = None
            ctx.selected_route_name = None
            ctx.boarding_stop_id = None
            ctx.boarding_stop_name = None
            ctx.alighting_stop_id = None
            ctx.alighting_stop_name = None
            ctx.last_direct_routes = []
            ctx.last_transfer_routes = []
            ctx.last_fare_estimate = None
            ctx.last_timetable_response = None

            if search_res.clarification_question:
                msg = search_res.clarification_question
            else:
                msg = {
                    "mr-IN": f"{orig_raw} ते {dest_raw} दरम्यान थेट किंवा जोडणी मार्ग आढळला नाही. कृपया थांब्याचे नाव तपासून पुन्हा विचारा.",
                    "hi-IN": f"{orig_raw} से {dest_raw} के बीच कोई सीधा या कनेक्टिंग रूट नहीं मिला। कृपया स्टॉप का नाम जांचकर पुनः प्रयास करें।",
                    "en-IN": f"No direct or connecting bus route found between {orig_raw} and {dest_raw}. Please verify the stop names and try again."
                }.get(lang, f"No route found between {orig_raw} and {dest_raw}.")
            return self._response(msg, "route_search", lang=lang)

    def _restore_local_snapshot(self, session_id: str, pre_snapshot: Optional[SessionTransitContext]) -> None:
        """Restores prior local context snapshot if a locked session commit fails closed."""
        with self.sessions._lock:
            if pre_snapshot is not None:
                self.sessions._local[session_id] = pre_snapshot
            else:
                self.sessions._local.pop(session_id, None)

    def update_policy_metadata(
        self,
        session_id: str,
        active_policy_category: Optional[str],
        active_domain_entities: List[str],
        timeout: float = 1.0,
    ) -> bool:
        """
        Updates policy follow-up metadata under a short per-session lock after re-reading
        the latest authoritative context so concurrent journey/session edits are never overwritten.
        """
        if not session_id:
            return False
        with self.session_lock(session_id, timeout=timeout) as lock:
            pre_ctx = self.get_context(session_id)
            pre_snapshot = pre_ctx.model_copy(deep=True) if pre_ctx is not None else None
            try:
                latest = self.get_context(session_id)
                if latest is None:
                    return False
                latest.active_policy_category = active_policy_category
                latest.active_domain_entities = list(active_domain_entities)
                lock.ensure_ownership()
                self.save_context(latest)
                return True
            except SessionLockAcquisitionError:
                self._restore_local_snapshot(session_id, pre_snapshot)
                raise

    def build_llm_history(self, session_id: str, max_turns: int = 3) -> List[Dict[str, str]]:
        """
        Builds chronological user/assistant conversation history from finalized turns in
        ContextEngine without including un-finalized placeholders or duplicating current queries.
        """
        ctx = self.get_context(session_id)
        if ctx is None:
            return []

        history: List[Dict[str, str]] = []
        for turn in ctx.recent_turns:
            if not isinstance(turn, dict):
                continue
            if turn.get("is_placeholder") or turn.get("response_source") in ("pending_llm", "degraded_recovery"):
                continue
            a_txt = str(turn.get("response_text") or "").strip()
            if not a_txt:
                continue
            u_txt = str(turn.get("user_text") or turn.get("norm_q") or "").strip()
            if u_txt:
                history.append({"role": "user", "content": u_txt})
            history.append({"role": "assistant", "content": a_txt})

        if not history and ctx.last_response_text and str(ctx.last_response_text).strip():
            history.append({"role": "assistant", "content": str(ctx.last_response_text).strip()})

        max_msgs = max(1, int(max_turns)) * 2
        return history[-max_msgs:]

    def record_assistant_response(
        self,
        session_id: str,
        response_text: Optional[str],
        expected_turn_id: Optional[int] = None,
        intent: Optional[str] = None,
        response_source: str = "gemini_llm",
        timeout: float = 1.0,
    ) -> bool:
        """
        Persists the actual caller-facing assistant response (e.g. from Gemini / orchestrator)
        under the distributed session lock without mutating stale/superseded turns or persisting
        empty/degraded fallback placeholders.
        """
        if not session_id or not isinstance(response_text, str):
            return False
        clean_reply = response_text.strip()
        if not clean_reply:
            return False
        if response_source == "degraded_recovery" or intent in ("degraded_llm_recovery", "degraded_context_recovery"):
            return False

        with self.session_lock(session_id, timeout=timeout) as lock:
            pre_ctx = self.get_context(session_id)
            pre_snapshot = pre_ctx.model_copy(deep=True) if pre_ctx is not None else None
            try:
                ctx = self.get_context(session_id)
                if ctx is None:
                    return False

                if expected_turn_id is not None and int(ctx.turn_count) != int(expected_turn_id):
                    logger.info(
                        f"[ContextEngine] Ignoring stale assistant response for session {session_id}: "
                        f"expected turn {expected_turn_id}, current turn {ctx.turn_count}"
                    )
                    return False

                matched_entry = None
                for entry in reversed(ctx.recent_turns):
                    if not isinstance(entry, dict):
                        continue
                    if expected_turn_id is None or entry.get("turn_id") == int(expected_turn_id):
                        matched_entry = entry
                        break

                if matched_entry is not None:
                    matched_entry["response_text"] = clean_reply
                    matched_entry["response_source"] = str(response_source or "gemini_llm")
                    matched_entry["is_placeholder"] = False
                    if intent:
                        matched_entry["intent"] = str(intent)

                if intent != "repeat":
                    ctx.last_response_text = clean_reply
                if intent:
                    ctx.last_intent = str(intent)

                lock.ensure_ownership()
                self.save_context(ctx)
                return True
            except SessionLockAcquisitionError:
                self._restore_local_snapshot(session_id, pre_snapshot)
                raise

    def process_turn(
        self,
        session_id: str,
        user_text: str,
        language: str = "mr-IN"
    ) -> Dict[str, Any]:
        """
        Processes a conversation turn deterministically using structured session context.
        Updates ctx.last_response_text for finalized deterministic replies; defers LLM-handled
        turn persistence until record_assistant_response() commits the actual model output.
        """
        from backend.app.core.metrics import runtime_metrics

        t0 = time.perf_counter()
        with self.session_lock(session_id) as lock:
            pre_ctx = self.get_context(session_id)
            pre_snapshot = pre_ctx.model_copy(deep=True) if pre_ctx is not None else None
            raw_user_text = (user_text or "").strip()
            norm_q = re.sub(r'[\u0964\u0965\.,!\?]+', ' ', raw_user_text.lower())
            norm_q = re.sub(r'\s+', ' ', norm_q).strip()
            try:
                res = self._process_turn_internal(session_id, user_text, language=language)
                lock.ensure_ownership()
                ctx = self.get_context(session_id)
                if ctx:
                    turn_num = int(ctx.turn_count)
                    res["turn_id"] = turn_num
                    is_det = bool(res.get("handled_deterministically", True))
                    if is_det:
                        if res.get("intent") != "repeat" and res.get("response_text"):
                            ctx.last_response_text = res["response_text"]
                        if norm_q and res.get("intent") not in ("ambient_noise", "repeat") and res.get("response_text"):
                            ctx.recent_turns.append({
                                "turn_id": turn_num,
                                "user_text": raw_user_text,
                                "norm_q": norm_q,
                                "intent": str(res.get("intent") or "general"),
                                "response_text": str(res.get("response_text") or ""),
                                "response_source": "deterministic",
                                "is_placeholder": False,
                            })
                            ctx.recent_turns = ctx.recent_turns[-6:]
                    else:
                        if norm_q and res.get("intent") not in ("ambient_noise", "repeat"):
                            ctx.recent_turns.append({
                                "turn_id": turn_num,
                                "user_text": raw_user_text,
                                "norm_q": norm_q,
                                "intent": str(res.get("intent") or "general"),
                                "response_text": "",
                                "response_source": "pending_llm",
                                "is_placeholder": True,
                            })
                            ctx.recent_turns = ctx.recent_turns[-6:]
                    self.save_context(ctx)
                runtime_metrics.observe_turn((time.perf_counter() - t0) * 1000.0)
                return res
            except SessionLockAcquisitionError:
                self._restore_local_snapshot(session_id, pre_snapshot)
                raise

    def _process_turn_internal(
        self,
        session_id: str,
        user_text: str,
        language: str = "mr-IN"
    ) -> Dict[str, Any]:
        """
        Processes a conversation turn deterministically using structured session context.
        Returns:
        {
            "handled_deterministically": bool,
            "response_text": str,
            "intent": str,
            "map_action": Optional[Dict[str, Any]],
            "is_terminated": bool
        }
        """
        user_text = normalize_stt_phonetics(user_text)
        ctx = self.get_or_create_context(session_id, language=language)
        ctx.turn_count += 1
        intent = self.detect_intent(user_text, ctx)
        ctx.last_intent = intent
        if intent not in ("acknowledgment", "repeat", "ambient_noise"):
            ctx.consecutive_ack_count = 0
        lang = ctx.language

        # -------------------------------------------------------------
        # 0A. Upfront Language Selection Choice
        # -------------------------------------------------------------
        if intent in ("language_choice_mr", "language_choice_hi", "language_choice_en"):
            if intent == "language_choice_mr":
                ctx.language = "mr-IN"
                reply = "धन्यवाद! मी सिटीलिंक नाशिक व्हॉइस असिस्टंट आहे. आपल्याला कोणत्या बस मार्गाची, वेळेची किंवा तिकीट दराची माहिती हवी आहे?"
            elif intent == "language_choice_hi":
                ctx.language = "hi-IN"
                reply = "धन्यवाद! मैं सिटीलिंक नाशिक वॉइस असिस्टेंट हूँ। आपको किस बस रूट, समय या टिकट किराए की जानकारी चाहिए?"
            else:
                ctx.language = "en-IN"
                reply = "Thank you! I am your CityLinc Nashik Voice Assistant. Where would you like to travel or which bus information do you need?"

            ctx.language_locked = True
            ctx.awaiting_language_selection = False
            lang = ctx.language
            return self._response(reply, intent, lang=lang, speech_text=reply)

        if intent == "language_selection_retry":
            retry_msg = (
                "मला तुमची भाषा नीट समजली नाही. कृपया मराठी, हिंदी किंवा इंग्रजी — कोणती भाषा निवडावी ते सांगा."
            )
            return self._response(retry_msg, "language_selection_retry", lang=lang, speech_text=retry_msg)

        # Lock language ONLY when user selects a language or makes a genuine actionable transit/booking request
        # Never permanently lock language on noise, standalone acknowledgements, or ambiguous retry utterances
        actionable_first_turn_intents = {
            "pass_booking", "route_search", "next_bus", "timetable", "fare", "stops",
            "helpline_complaint", "hospital_count", "nearby_hospital", "hospital_distance",
            "hospital_navigation", "location_declaration", "intercity_out_of_domain", "termination",
        }
        if getattr(ctx, "awaiting_language_selection", False):
            if intent in actionable_first_turn_intents:
                ctx.awaiting_language_selection = False
                ctx.language_locked = True

        # -------------------------------------------------------------
        # 0. Ambient / Off-Domain Noise Filtering Intent
        # -------------------------------------------------------------
        if intent == "ambient_noise":
            logger.info(f"[ContextEngine] Silently ignoring ambient noise / off-domain chatter: '{user_text}'")
            return self._response(
                "",
                "ambient_noise",
                handled_deterministically=True,
                speech_text="",
                chat_text="",
                ignore_playback=True,
                lang=lang
            )

        # -------------------------------------------------------------
        # 0B. Out-of-Domain Non-Transit Intent
        # -------------------------------------------------------------
        if intent == "out_of_domain":
            msg = {
                "mr-IN": "मी सिटीलिंक नाशिक बस सेवेचा सहाय्यक आहे. मी फक्त नाशिक शहरातील बस मार्ग, वेळापत्रक आणि तिकिटांबद्दल मदत करू शकतो.",
                "hi-IN": "मैं सिटीलिंक नाशिक बस सेवा का सहायक हूँ। मैं केवल नाशिक शहर के बस मार्ग, समय-सारणी और टिकटों के बारे में सहायता कर सकता हूँ।",
                "en-IN": "I am the CityLinc Nashik bus assistant. I can only assist with Nashik city bus routes, schedules, and fares."
            }.get(lang, "I am the CityLinc Nashik bus assistant. I can only assist with Nashik city bus routes, schedules, and fares.")
            return self._response(
                msg,
                "out_of_domain",
                lang=lang,
                handled_deterministically=True,
                speech_text=msg
            )

        # -------------------------------------------------------------
        # 1. Termination Intent
        # -------------------------------------------------------------
        if intent == "termination":
            ctx.is_terminated = True
            msg = {
                "mr-IN": "सिटीलिंक नाशिक बस सेवेचा वापर केल्याबद्दल धन्यवाद! आपला प्रवास सुखकर होवो. बाय!",
                "hi-IN": "सिटीलिंक नाशिक बस सेवा का उपयोग करने के लिए धन्यवाद! आपकी यात्रा मंगलमय हो। अलविदा!",
                "en-IN": "Thank you for using CityLinc Nashik bus assistant! Have a safe and pleasant journey. Goodbye!"
            }.get(lang, "Goodbye!")
            return self._response(msg, "termination", is_terminated=True, lang=lang)

        if intent == "termination_clarification":
            msg = {
                "mr-IN": "तुम्हाला कॉल पुढे सुरू ठेवायचा आहे की कॉल बंद करायचा आहे? कृपया स्पष्ट सांगा.",
                "hi-IN": "क्या आप कॉल जारी रखना चाहते हैं या कॉल बंद करना चाहते हैं? कृपया स्पष्ट बताएं।",
                "en-IN": "Would you like to continue this call or end it? Please let me know."
            }.get(lang, "Would you like to continue this call or end it?")
            return self._response(msg, "termination_clarification", is_terminated=False, lang=lang, speech_text=msg)

        # -------------------------------------------------------------
        # 1B. Deterministic Bus Pass Appointment Booking State Machine
        # -------------------------------------------------------------
        if intent == "pass_booking":
            from backend.app.services.pass_booking_service import pass_booking_service
            from backend.app.services.voice_bookings import process_booking_turn

            b_res = process_booking_turn(
                ctx=ctx,
                user_text=user_text,
                lang=lang,
                booking_service=self.booking_service or pass_booking_service,
            )
            return self._response(
                b_res["response_text"],
                intent=b_res.get("intent", "pass_booking"),
                lang=lang,
                handled_deterministically=True,
                speech_text=b_res.get("speech_text"),
            )

        # -------------------------------------------------------------
        # 2. Polite Thanks (Keeps session alive)
        # -------------------------------------------------------------
        if intent == "thanks":
            msg = {
                "mr-IN": "काही हरकत नाही! मी तुम्हाला मार्ग, वेळापत्रक किंवा बस पासबद्दल आणखी काही मदत करू का?",
                "hi-IN": "आपका स्वागत है! क्या आपको रूट, समय-सारणी या बस पास के बारे में कोई और सहायता चाहिए?",
                "en-IN": "You are welcome! Would you like any further assistance regarding bus routes, timetables, or passes?"
            }.get(lang, "You are welcome!")
            return self._response(msg, "thanks", lang=lang)

        # -------------------------------------------------------------
        # 2A-1. Affirmation / Acknowledgment Intent ("हो.", "हो, बरं सर.", "बरं सर")
        # -------------------------------------------------------------
        if intent == "acknowledgment":
            ctx.consecutive_ack_count = int(getattr(ctx, "consecutive_ack_count", 0)) + 1
            if ctx.consecutive_ack_count >= 2:
                if ctx.consecutive_ack_count == 2:
                    msg = {
                        "mr-IN": "तुम्हाला बस मार्ग आणि वेळेची माहिती हवी आहे की बस पास अपॉइंटमेंट बुक करायची आहे? कृपया स्पष्ट सांगा.",
                        "hi-IN": "क्या आपको बस रूट और समय की जानकारी चाहिए या बस पास अपॉइंटमेंट बुक करनी है? कृपया स्पष्ट बताएं।",
                        "en-IN": "Would you like bus route and timetable information, or would you like to book a bus pass appointment? Please let me know."
                    }.get(lang, "Do you need bus information or a bus pass appointment?")
                else:
                    msg = {
                        "mr-IN": "मला तुमचा प्रश्न समजला नाही. बस माहिती हवी असल्यास ठिकाण सांगा, पास अपॉइंटमेंटसाठी 'पास बुक करा' म्हणा, किंवा कॉल बंद करण्यासाठी 'नाही' सांगा.",
                        "hi-IN": "मैं आपकी बात समझ नहीं पाया। बस की जानकारी के लिए जगह का नाम बताएं, पास बुकिंग के लिए 'पास बुक करें' बोलें, या कॉल बंद करने के लिए 'नहीं' कहें।",
                        "en-IN": "I didn't catch a specific request. Tell me your bus route, say 'book pass appointment', or say 'no' to end the call."
                    }.get(lang, "Please tell me if you need bus info, a pass appointment, or wish to end the call.")
                return self._response(msg, "acknowledgment_clarification", lang=lang, speech_text=msg)

            if ctx.origin and not ctx.destination:
                msg = {
                    "mr-IN": f"हो, आपण {ctx.origin_display or ctx.origin} वरून प्रवास करत आहात. तुम्हाला कोठे जायचे आहे?",
                    "hi-IN": f"हाँ, आप {ctx.origin_display or ctx.origin} से यात्रा कर रहे हैं। आपको कहाँ जाना है?",
                    "en-IN": f"Yes, traveling from {ctx.origin_display or ctx.origin}. Where would you like to go?"
                }.get(lang, "Where would you like to travel?")
            elif ctx.origin and ctx.destination:
                msg = {
                    "mr-IN": f"होय, आपण {ctx.origin_display or ctx.origin} ते {ctx.destination_display or ctx.destination} प्रवासाबाबत बोलत आहात. आपल्याला पुढची बस वेळ जाणून घ्यायची आहे की तिकीट दर?",
                    "hi-IN": f"हाँ, आप {ctx.origin_display or ctx.origin} से {ctx.destination_display or ctx.destination} यात्रा के बारे में बात कर रहे हैं। क्या आप अगली बस का समय या किराया जानना चाहते हैं?",
                    "en-IN": f"Yes, discussing travel between {ctx.origin_display or ctx.origin} and {ctx.destination_display or ctx.destination}. Would you like to know the next bus timing or fare?"
                }.get(lang, f"Yes, for {ctx.origin} to {ctx.destination}, would you like timings or fare?")
            else:
                msg = {
                    "mr-IN": "होय, सांगा, आपल्याला कोणत्या बस मार्गाची, वेळेची किंवा थांब्याची माहिती हवी आहे?",
                    "hi-IN": "हाँ, बताइए, आपको किस बस रूट, समय या स्टॉप की जानकारी चाहिए?",
                    "en-IN": "Yes, please tell me which bus route, timetable, or stop information you need."
                }.get(lang, "How can I help you with CityLinc buses?")
            return self._response(msg, "acknowledgment", lang=lang)

        # -------------------------------------------------------------
        # 2A-2. Negation Intent ("नाही.", "नाही सर", "नको")
        # -------------------------------------------------------------
        if intent == "negation":
            # If the previous turn was polite thanks ("काही हरकत नाही! मी तुम्हाला आणखी काही मदत करू का?")
            # or if last response asked about more help: user saying 'नाही' means TERMINATE / SATISFIED CLOSURE!
            asked_more_help = ctx.last_intent == "thanks" or (ctx.last_response_text and any(h in ctx.last_response_text for h in ["आणखी काही मदत", "और कोई मदद", "further assistance", "मदत करू का"]))
            if asked_more_help:
                ctx.is_terminated = True
                msg = {
                    "mr-IN": "सिटीलिंक नाशिक बस सेवेचा वापर केल्याबद्दल धन्यवाद! आपला प्रवास सुखकर होवो. बाय!",
                    "hi-IN": "सिटीलिंक नाशिक बस सेवा का उपयोग करने के लिए धन्यवाद! आपकी यात्रा मंगलमय हो। अलविदा!",
                    "en-IN": "Thank you for using CityLinc Nashik bus assistant! Have a safe and pleasant journey. Goodbye!"
                }.get(lang, "Goodbye! Have a safe journey.")
                return self._response(msg, "termination", is_terminated=True, lang=lang)

            # Clear active journey context from this session AND purge caller_memory so old trip is never resurrected!
            self.clear_journey_context(session_id)
            if ctx.caller_phone:
                self.purge_caller_memory(ctx.caller_phone)

            msg = {
                "mr-IN": "ठीक आहे, काही अडचण नाही. आपल्याला बस मार्ग, वेळ किंवा पास संबंधित इतर काही माहिती हवी असल्यास नक्की विचारा.",
                "hi-IN": "ठीक है, कोई बात नहीं। यदि आपको बस रूट, समय या पास से संबंधित कोई अन्य जानकारी चाहिए तो बेझिझक पूछें।",
                "en-IN": "Alright, no problem. Feel free to ask if you need any other bus routes, timings, or pass details."
            }.get(lang, "Alright! Let me know if you need any other bus details.")
            return self._response(msg, "negation", lang=lang)

        # -------------------------------------------------------------
        # 2B. Greeting Intent
        # -------------------------------------------------------------
        if intent == "greeting":
            msg = {
                "mr-IN": "नमस्कार! मी सिटीलिंक नाशिक व्हॉइस असिस्टंट आहे. मी आपल्याला बस मार्ग, वेळापत्रक आणि तिकीट दरांची माहिती देऊ शकतो. आपल्याला कोठे जायचे आहे किंवा कोणत्या बसची माहिती हवी आहे?",
                "hi-IN": "नमस्ते! मैं सिटीलिंक नाशिक वॉइस असिस्टेंट हूँ। मैं आपको बस रूट, समय सारणी और टिकट किराए की जानकारी दे सकता हूँ। आपको कहाँ जाना है या किस बस की जानकारी चाहिए?",
                "en-IN": "Hello! I am your CityLinc Nashik Voice Assistant. I can help you with bus routes, timetables, and fares. Where would you like to travel or which bus information do you need?"
            }.get(lang, "Hello! How can I assist with your CityLinc transit journey today?")
            return self._response(msg, "greeting", lang=lang)

        # -------------------------------------------------------------
        # 2C. Number Pronunciation Preference Intent
        # -------------------------------------------------------------
        if intent == "number_pronunciation_preference":
            t_low = user_text.lower()
            if any(w in t_low for w in ["मराठी", "marathi"]):
                ctx.pronounce_numbers_lang = "mr-IN"
                msg = "होय, आतापासून मी सर्व बस क्रमांक, वेळ आणि भाडे मराठी शब्दात सांगेन."
            elif any(w in t_low for w in ["हिंदी", "hindi"]):
                ctx.pronounce_numbers_lang = "hi-IN"
                msg = "जी हाँ, अब से मैं सभी बस नंबर, समय और किराया हिंदी शब्दों में बोलूँगा।"
            elif any(w in t_low for w in ["english", "इंग्रजी", "इंग्लिश"]):
                ctx.pronounce_numbers_lang = "en-IN"
                msg = "Sure, I will pronounce all bus route numbers, timings, and fares in English words."
            else:
                msg = {
                    "mr-IN": "होय, आतापासून मी सर्व बस क्रमांक, वेळ आणि भाडे मराठी शब्दात सांगेन.",
                    "hi-IN": "जी हाँ, अब से मैं सभी बस नंबर, समय और किराया शब्दों में बोलूँगा।",
                    "en-IN": "Sure, I will pronounce all bus route numbers, timings, and fares in words."
                }.get(lang, "Understood. Numbers will be pronounced in words.")

            ctx.pronounce_numbers_in_words = True
            return self._response(msg, "number_pronunciation_preference", lang=lang)

        # -------------------------------------------------------------
        # 2C2. Language Switch Intent
        # -------------------------------------------------------------
        if intent in ("language_switch_hi", "language_switch_en", "language_switch_mr"):
            if getattr(ctx, "language_locked", False) and ctx.turn_count > 1:
                locked_names = {
                    "mr-IN": "मराठी",
                    "hi-IN": "हिंदी",
                    "en-IN": "इंग्रजी (English)"
                }
                cur_name = locked_names.get(ctx.language, "मराठी")
                if ctx.language == "mr-IN":
                    msg = f"आपण या कॉलसाठी सुरुवातीला {cur_name} भाषा निवडली आहे. हा संपूर्ण कॉल याच भाषेत सुरू राहील. आपल्याला नाशिक बस सेवेबाबत काय माहिती हवी आहे?"
                elif ctx.language == "hi-IN":
                    msg = f"आपने इस कॉल के लिए शुरुआत में {cur_name} भाषा चुनी है। यह कॉल इसी भाषा में जारी रहेगा। आपको बस सेवा के बारे में क्या जानकारी चाहिए?"
                else:
                    msg = f"You selected {cur_name} at the start of this call. The conversation will remain in {cur_name}. How may I help you with CityLinc buses?"
                return self._response(msg, "language_locked_notice", lang=ctx.language, speech_text=msg)

            target_lang = "hi-IN" if intent == "language_switch_hi" else ("en-IN" if intent == "language_switch_en" else "mr-IN")
            ctx.language = target_lang
            ctx.awaiting_language_selection = False
            if ctx.origin and ctx.destination:
                # Active route already known: summarize in requested language
                orig_name = ctx.origin_display or ctx.origin
                dest_name = ctx.destination_display or ctx.destination
                msg = {
                    "hi-IN": f"जी हाँ, मैं हिंदी में बात कर सकता हूँ। {orig_name} से {dest_name} के लिए सीधी बस उपलब्ध है। क्या आप समय या किराया जानना चाहते हैं?",
                    "en-IN": f"Sure, I can assist you in English. Direct buses are available between {orig_name} and {dest_name}. Would you like to know timings or fares?",
                    "mr-IN": f"होय, मी मराठीत माहिती देतो. {orig_name} ते {dest_name} साठी थेट बस उपलब्ध आहे. आपल्याला वेळ की भाडे जाणून घ्यायचे आहे?"
                }.get(target_lang, "Language switched.")
            else:
                msg = {
                    "hi-IN": "जी हाँ, मैं हिंदी में बात कर सकता हूँ। मैं सिटीलिंक बस सेवा का सहायक हूँ। आपको कहाँ जाना है बताएं?",
                    "en-IN": "Sure, I can assist you in English. I am CityLinc Nashik bus assistant. Where would you like to travel?",
                    "mr-IN": "होय, मी मराठीत बोलू शकतो. मी सिटीलिंक नाशिक बस सेवेचा सहाय्यक आहे. आपल्याला कोठे प्रवास करायचा आहे?"
                }.get(target_lang, "How can I assist you?")
            return self._response(msg, intent, lang=target_lang, speech_text=msg)

        # -------------------------------------------------------------
        # 2D. Repeat / Audio Clarification Intent
        # -------------------------------------------------------------
        if intent == "repeat":
            if ctx.last_response_text:
                msg = {
                    "mr-IN": f"मी पुन्हा सांगतो: {ctx.last_response_text}",
                    "hi-IN": f"मैं फिर से दोहराता हूँ: {ctx.last_response_text}",
                    "en-IN": f"Repeating: {ctx.last_response_text}"
                }.get(lang, f"Repeating: {ctx.last_response_text}")
            else:
                msg = {
                    "mr-IN": "मी सिटीलिंक नाशिक व्हॉइस असिस्टंट आहे. आपल्याला कोठे प्रवास करायचा आहे किंवा कोणत्या बसची माहिती हवी आहे?",
                    "hi-IN": "मैं सिटीलिंक नाशिक वॉइस असिस्टेंट हूँ। आपको कहाँ जाना है या किस बस की जानकारी चाहिए?",
                    "en-IN": "I am CityLinc Nashik Voice Assistant. Where would you like to travel or which bus information do you need?"
                }.get(lang, "How can I assist you with CityLinc buses?")
            return self._response(msg, "repeat", lang=lang)

        # -------------------------------------------------------------
        # 2D-2. Conversation Memory Recall / Previous Discussion
        # -------------------------------------------------------------
        if intent == "conversation_recall":
            orig = ctx.origin_display or ctx.origin
            dest = ctx.destination_display or ctx.destination
            rnos = ctx.last_direct_routes or ([ctx.selected_rno] if ctx.selected_rno else [])
            rno_str = ", ".join(str(r) for r in rnos[:3]) if rnos else ""

            if orig and dest:
                route_part_mr = f" (बस मार्ग: {rno_str})" if rno_str else ""
                route_part_hi = f" (बस रूट: {rno_str})" if rno_str else ""
                route_part_en = f" (Route: {rno_str})" if rno_str else ""
                msg = {
                    "mr-IN": f"होय, मला आठवते! आपण {orig} ते {dest} दरम्यानच्या प्रवासाबद्दल विचारले होते{route_part_mr}. आपल्याला या प्रवासाबद्दल आणखी काय जाणून घ्यायचे आहे?",
                    "hi-IN": f"जी हाँ, मुझे याद है! आपने {orig} से {dest} की यात्रा के बारे में पूछा था{route_part_hi}। आप इस बारे में और क्या जानना चाहते हैं?",
                    "en-IN": f"Yes, I remember! You asked about travel between {orig} and {dest}{route_part_en}. What else would you like to know?"
                }.get(lang, f"Yes, you asked about travel between {orig} and {dest}.")
            elif rnos:
                msg = {
                    "mr-IN": f"होय, मला आठवते! आपण बस क्रमांक {rno_str} बद्दल विचारले होते. मी आपल्याला याबद्दल अधिक काय मदत करू?",
                    "hi-IN": f"जी हाँ, मुझे याद है! आपने बस नंबर {rno_str} के बारे में पूछा था। मैं इसमें आपकी और क्या सहायता करूँ?",
                    "en-IN": f"Yes, I remember! You asked about bus route {rno_str}. How else can I assist you with this?"
                }.get(lang, f"Yes, you asked about bus {rno_str}.")
            elif orig:
                msg = {
                    "mr-IN": f"होय, मला आठवते! आपण सांगितले होते की आपण सध्या {orig} जवळ आहात. आपल्याला कोठे जायचे आहे ते सांगा.",
                    "hi-IN": f"जी हाँ, मुझे याद है! आपने बताया था कि आप अभी {orig} के पास हैं। आपको कहाँ जाना है बताइए?",
                    "en-IN": f"Yes, I remember! You mentioned you are near {orig}. Where would you like to go?"
                }.get(lang, f"Yes, you mentioned you are near {orig}.")
            elif ctx.last_response_text:
                clean_prev = ctx.last_response_text.split("।")[0].split(".")[0].strip()
                msg = {
                    "mr-IN": f"होय, मला आठवते! आपण नुकतीच ही चर्चा केली होती: {clean_prev}.",
                    "hi-IN": f"जी हाँ, मुझे याद है! हमने अभी चर्चा की थी: {clean_prev}।",
                    "en-IN": f"Yes, I remember! We were just discussing: {clean_prev}."
                }.get(lang, f"Yes! We were discussing: {clean_prev}.")
            else:
                msg = {
                    "mr-IN": "आपण नुकतेच संभाषण सुरू केले आहे. आपल्याला कोणत्या बस मार्गाची किंवा थांब्याची माहिती हवी आहे ते सांगा.",
                    "hi-IN": "हमने अभी बातचीत शुरू की है। कृपया बताइए आपको किस बस रूट या स्टॉप की जानकारी चाहिए?",
                    "en-IN": "We just started our conversation. Please let me know which bus route or stop you need."
                }.get(lang, "How may I help you with CityLinc buses?")

            return self._response(msg, "conversation_recall", speech_text=msg, lang=lang)

        # Clear pending complaint bus flag once user transitions away from complaint follow-up
        if intent != "helpline_complaint":
            ctx.pending_complaint_bus = False

        # General consecutive repeated-query loop breaker (skip explicit repeat, greetings, termination, complaint bus follow-up)
        norm_rep_q = re.sub(r'[\u0964\u0965\.,!\?]+', ' ', (user_text or "").strip().lower())
        norm_rep_q = re.sub(r'\s+', ' ', norm_rep_q).strip()
        if (
            norm_rep_q
            and len(norm_rep_q) >= 4
            and ctx.recent_turns
            and ctx.recent_turns[-1].get("norm_q") == norm_rep_q
            and not ctx.metadata.get("complaint_bus_candidate")
            and intent not in ("repeat", "greeting", "thanks", "acknowledgment", "negation", "termination", "termination_clarification", "ambient_noise", "out_of_domain", "conversation_recall", "language_choice_mr", "language_choice_hi", "language_choice_en", "language_switch_mr", "language_switch_hi", "language_switch_en")
        ):
            orig_d = ctx.origin_display or ctx.origin
            dest_d = ctx.destination_display or ctx.destination
            rnos_d = ctx.last_direct_routes or ([ctx.selected_rno] if ctx.selected_rno else [])
            if orig_d and not dest_d:
                loop_msg = {
                    "mr-IN": f"तुमचा सध्याचा थांबा {orig_d} नोंदवला आहे. कृपया पुढची माहिती देण्यासाठी तुम्ही कुठे जाऊ इच्छिता ते सांगा.",
                    "hi-IN": f"आपका स्टॉप {orig_d} दर्ज है। आगे की जानकारी के लिए कृपया बताएं आपको कहाँ जाना है?",
                    "en-IN": f"I have noted your location as {orig_d}. Please tell me your destination so I can find the right bus.",
                }.get(lang, f"Noted {orig_d}. Where would you like to travel?")
            elif orig_d and dest_d and rnos_d:
                r_list = ", ".join(str(r) for r in rnos_d[:3])
                loop_msg = {
                    "mr-IN": f"{orig_d} ते {dest_d} साठी बस क्रमांक {r_list} उपलब्ध आहे. तुम्हाला याचे वेळापत्रक, थांबे किंवा तिकीट दर हवा आहे का, की दुसऱ्या मार्गाची माहिती हवी आहे?",
                    "hi-IN": f"{orig_d} से {dest_d} के लिए बस नंबर {r_list} उपलब्ध है। क्या आपको इसका समय, स्टॉप या किराया जानना है, या किसी अन्य रूट की जानकारी चाहिए?",
                    "en-IN": f"For {orig_d} to {dest_d}, bus {r_list} is available. Would you like its timetable, stops, or fare, or another route?",
                }.get(lang, f"Bus {r_list} runs from {orig_d} to {dest_d}.")
            elif ctx.selected_rno:
                loop_msg = {
                    "mr-IN": f"बस क्रमांक {ctx.selected_rno} बद्दल आपल्याला वेळापत्रक, सर्व थांबे, तिकीट दर किंवा इतर मार्गाची माहिती हवी आहे का?",
                    "hi-IN": f"बस नंबर {ctx.selected_rno} के बारे में क्या आपको समय, स्टॉप, किराया या किसी अन्य रूट की जानकारी चाहिए?",
                    "en-IN": f"Regarding bus {ctx.selected_rno}, would you like its timetable, stops, fare, or a different bus route?",
                }.get(lang, f"Would you like timetable, stops, or fare for bus {ctx.selected_rno}?")
            else:
                loop_msg = {
                    "mr-IN": "आपला प्रश्न मला समजला आहे. कृपया थोड्या वेगळ्या शब्दांत विचाराल का किंवा बस क्रमांक, थांबा किंवा ठिकाणाचे नाव सांगाल का?",
                    "hi-IN": "मुझे आपका प्रश्न मिल गया है। कृपया थोड़ा अलग शब्दों में बताएं या बस नंबर, स्टॉप या जगह का नाम बताएं।",
                    "en-IN": "I heard your question. Could you rephrase slightly or share the specific bus number, stop, or destination?",
                }.get(lang, "Could you rephrase or share the specific bus number or stop name?")
            if loop_msg != ctx.recent_turns[-1].get("response_text"):
                return self._response(loop_msg, intent, lang=lang, speech_text=loop_msg)

        # -------------------------------------------------------------
        # 2E. Helpline, Lost & Found, and Complaints Intent
        # -------------------------------------------------------------
        if intent == "helpline_complaint":
            cand_bus = ctx.metadata.pop("complaint_bus_candidate", None)
            if cand_bus:
                ctx.pending_complaint_bus = False
                ctx.metadata["complaint_bus_followup"] = cand_bus
                msg = {
                    "mr-IN": f"धन्यवाद! मी तुमच्या तक्रारीत बस क्रमांक {cand_bus} नोंदवला आहे. याबाबत नियंत्रण कक्ष आवश्यक ती कारवाई करेल. आपल्याला आणखी काही मदत हवी आहे का?",
                    "hi-IN": f"धन्यवाद! मैंने आपकी शिकायत में बस नंबर {cand_bus} दर्ज कर लिया है। कंट्रोल रूम इस पर आवश्यक कार्रवाई करेगा। क्या आपको कोई और सहायता चाहिए?",
                    "en-IN": f"Thank you! I have added bus number {cand_bus} to your complaint. Our control room will take necessary action. Do you need any further help?",
                }.get(lang, f"Added bus number {cand_bus} to your complaint.")
                return self._response(msg, "helpline_complaint", lang=lang, speech_text=msg, chat_text=msg)

            msg = {
                "mr-IN": "बसमध्ये सामान विसरल्यास किंवा तक्रारीसाठी सिटीलिंक हेल्पलाइन 1800 233 0088 किंवा 0253-2578500 वर कॉल करा, किंवा जुने सीबीएस व निमाणी नियंत्रण कक्षात संपर्क साधा.",
                "hi-IN": "बस में सामान छूटने या शिकायत के लिए सिटीलिंक हेल्पलाइन 1800 233 0088 या 0253-2578500 पर कॉल करें, या पुराने सीबीएस और निमाणी कंट्रोल रूम में संपर्क करें।",
                "en-IN": "For lost items or complaints, call CityLinc helpline 1800 233 0088 or 0253-2578500, or contact the Control Room at Old CBS or Nimani."
            }.get(lang, "CityLinc Helpline: 1800 233 0088 or 0253-2578500. Control Room at Old CBS and Nimani.")

            q_lower = (user_text or "").lower()
            is_pure_number_lookup = any(nw in q_lower for nw in ("नंबर", "क्रमांक", "contact number", "helpline number")) and not any(
                lw in q_lower for lw in ("हरवल", "विसर", "गहाळ", "तक्रार", "कम्प्लेंट", "lost", "complaint", "haravla", "haravali", "visarla", "rahili", "kho", "takrar", "shikayat")
            )
            if is_pure_number_lookup:
                ctx.pending_complaint_bus = False
                short_spoken = {
                    "mr-IN": "सिटीलिंक हेल्पलाइन नंबर 1800 233 0088 आहे.",
                    "hi-IN": "सिटीलिंक हेल्पलाइन नंबर 1800 233 0088 है।",
                    "en-IN": "The CityLinc helpline number is 1800 233 0088.",
                }.get(lang, msg)
            else:
                has_explicit_bus = bool(self._extract_route_number(user_text))
                ctx.pending_complaint_bus = not has_explicit_bus
                short_spoken = {
                    "mr-IN": "काळजी करू नका, मदतीसाठी जुने सीबीएस किंवा निमाणी नियंत्रण कक्षात संपर्क साधा.",
                    "hi-IN": "चिंता न करें, सहायता के लिए पुराने सीबीएस या निमाणी कंट्रोल रूम में संपर्क करें।",
                    "en-IN": "Don't worry, please contact the Control Room at Old CBS or Nimani for help.",
                }.get(lang, msg)

            return self._response(msg, "helpline_complaint", lang=lang, speech_text=short_spoken, chat_text=msg)

        # -------------------------------------------------------------
        # 2E-1. Human Operator Escalation Intent
        # -------------------------------------------------------------
        if intent == "human_escalation":
            msg = {
                "mr-IN": "मी तुम्हाला सिटीलिंकच्या मानवी ऑपरेटरकडे हस्तांतरित करत आहे. कृपया काही क्षण थांबा किंवा थेट ०२५३-२५७८५०० वर संपर्क साधा.",
                "hi-IN": "मैं आपको सिटीलिंक के मानव ऑपरेटर से कनेक्ट कर रहा हूँ। कृपया कुछ क्षण प्रतीक्षा करें या सीधे 0253-2578500 पर संपर्क करें।",
                "en-IN": "Transferring your call to a CityLinc human operator. Please hold or call 0253-2578500 directly."
            }.get(lang, "Connecting you to a human operator. Please hold.")
            return self._response(
                msg,
                "human_escalation",
                lang=lang,
                handled_deterministically=True,
                speech_text=msg
            )

        # -------------------------------------------------------------
        # 2F. Digital Payment Modes & UPI Intent
        # -------------------------------------------------------------
        if intent == "payment_modes":
            msg = {
                "mr-IN": "होय, सिटीलिंक बसेसमध्ये सर्व वाहकांकडे (Conductors) इलेक्ट्रॉनिक तिकीट मशिनवर UPI QR कोड उपलब्ध असतो, ज्याद्वारे तुम्ही PhonePe, Google Pay किंवा Paytm ने डिजिटल पेमेंट करून तिकीट काढू शकता. तसेच रोख रक्कम (Cash) आणि 'चलो स्मार्ट कार्ड' (Chalo Card) देखील स्वीकारले जाते.",
                "hi-IN": "हाँ, सिटीलिंक बसों में सभी कंडक्टरों के पास इलेक्ट्रॉनिक टिकट मशीन पर UPI QR कोड उपलब्ध रहता है, जिससे आप PhonePe, Google Pay या Paytm से भुगतान कर सकते हैं। इसके अलावा नकद (Cash) और चलो स्मार्ट कार्ड भी मान्य हैं।",
                "en-IN": "Yes, CityLinc bus conductors carry electronic ticket machines equipped with dynamic UPI QR codes for payments via PhonePe, Google Pay, and Paytm. Cash payments and Chalo Smart Cards are also fully accepted."
            }.get(lang, "UPI (PhonePe, Google Pay), Cash, and Chalo Smart Card are accepted on all CityLinc buses.")
            return self._response(msg, "payment_modes", lang=lang)

        # -------------------------------------------------------------
        # 2G. Luggage & Baggage Rules Intent
        # -------------------------------------------------------------
        if intent == "luggage":
            msg = {
                "mr-IN": "सिटीलिंक नियमांनुसार प्रवाशांसोबत १५ किलोपर्यंतचे (15 kg) वैयक्तिक सामान (उदा. हँडबॅग किंवा सामान्य बॅग) मोफत नेता येते. त्यापेक्षा जास्त वजनाचे किंवा मोठे व्यावसायिक सामान असल्यास एका बॅगसाठी अर्धे तिकीट (५०% भाडे) लगेज शुल्क म्हणून आकारले जाते.",
                "hi-IN": "सिटीलिंक नियमानुसार 15 किलोग्राम तक का व्यक्तिगत सामान (जैसे हैंडबैग या सूटकेस) मुफ्त ले जाया जा सकता है। इससे अधिक या बड़े व्यावसायिक सामान के लिए प्रति बैग 50% (आधा टिकट) लगेज शुल्क लागू होता है।",
                "en-IN": "Under CityLinc rules, personal baggage up to 15 kg is free of charge. For excess or bulky commercial luggage, a half-ticket (50% fare) is charged per bag as luggage fee."
            }.get(lang, "Personal luggage up to 15 kg is free. Excess luggage is charged at 50% half-ticket fare.")
            return self._response(msg, "luggage", lang=lang)

        # -------------------------------------------------------------
        # 2H. Senior Citizen Concession Intent
        # -------------------------------------------------------------
        if intent == "senior_citizen":
            msg = {
                "mr-IN": "सिटीलिंक बसेसमध्ये ६५ वर्षे (65 years) व त्यावरील ज्येष्ठ नागरिकांसाठी नाशिक महानगरपालिकेमार्फत विशेष सवलतीचा स्मार्ट पास मिळतो. दैनंदिन प्रवासासाठी वैध वयाचा पुरावा (आधार कार्ड किंवा ज्येष्ठ नागरिक ओळखपत्र) आवश्यक असतो. अधिक माहितीसाठी सीबीएस किंवा निमाणी येथील पास केंद्रावर संपर्क साधावा.",
                "hi-IN": "सिटीलिंक बसों में 65 वर्ष और उससे अधिक आयु के वरिष्ठ नागरिकों के लिए नाशिक नगर निगम द्वारा रियायती स्मार्ट पास प्रदान किया जाता है। इसके लिए आधार कार्ड या वरिष्ठ नागरिक पहचान पत्र आवश्यक है।",
                "en-IN": "CityLinc provides concessional transit smart passes for senior citizens aged 65 and above through Nashik Municipal Corporation. Valid age proof (Aadhaar or Senior Citizen ID) is required at CBS or Nimani pass counters."
            }.get(lang, "Senior citizens aged 65+ receive concessional passes with valid ID proof at CityLinc counters.")
            return self._response(msg, "senior_citizen", lang=lang)

        # -------------------------------------------------------------
        # 2I. Divyang / Disabled Concession Intent
        # -------------------------------------------------------------
        if intent == "divyang":
            msg = {
                "mr-IN": "सिटीलिंक बस सेवेत ४०% किंवा त्याहून अधिक दिव्यांगत्व (Disability) असलेल्या व्यक्तींसाठी नाशिक महानगरपालिकेकडून मोफत किंवा १००% सवलतीचा वार्षिक बस पास दिला जातो. हा पास मिळवण्यासाठी युडीआयडी (UDID) कार्ड किंवा जिल्हा शासकीय रुग्णालयाचे प्रमाणपत्र आवश्यक असते.",
                "hi-IN": "सिटीलिंक बस सेवा में 40% या अधिक दिव्यांगता वाले यात्रियों के लिए नाशिक नगर निगम द्वारा निःशुल्क/100% रियायती पास प्रदान किया जाता है। इसके लिए UDID कार्ड या जिला सिविल अस्पताल का प्रमाण पत्र आवश्यक है।",
                "en-IN": "For passengers with 40% or more disability, Nashik Municipal Corporation issues free/100% concessional CityLinc bus passes upon presentation of a valid UDID card or Civil Hospital certificate."
            }.get(lang, "Persons with 40%+ disability are eligible for free/concessional passes with UDID card.")
            return self._response(msg, "divyang", lang=lang)

        # -------------------------------------------------------------
        # 2J. Service Hours & Night Bus Intent
        # -------------------------------------------------------------
        if intent == "service_hours":
            msg = {
                "mr-IN": "सिटीलिंक बसेस नाशिक शहरात दररोज सकाळी साधारण ५:३० (5:30 AM) वाजल्यापासून रात्री १०:३० ते ११:०० (10:30 to 11:00 PM) वाजेपर्यंत धावतात. मध्यरात्री १२ नंतर नियमित सिटी बस सेवा उपलब्ध नसते. नाशिक रोड रेल्वे स्थानक ते सीबीएस दरम्यान पहाटे ५:०० वाजल्यापासूनच बसेस सुरू होतात.",
                "hi-IN": "सिटीलिंक बसें नाशिक शहर में प्रतिदिन सुबह 5:30 बजे से रात 10:30 से 11:00 बजे तक चलती हैं। मध्यरात्रि 12 बजे के बाद नियमित सिटी बस सेवा उपलब्ध नहीं रहती। नाशिक रोड रेलवे स्टेशन से सीबीएस के लिए सुबह 5:00 बजे से ही बसें शुरू हो जाती हैं।",
                "en-IN": "CityLinc buses operate daily from approx. 5:30 AM to 10:30–11:00 PM across Nashik. Regular city services do not run past midnight. Routes between Nashik Road Railway Station and CBS start early at 5:00 AM."
            }.get(lang, "CityLinc operates from 5:30 AM to 11:00 PM daily. Services between Nashik Road and CBS start at 5:00 AM.")
            return self._response(msg, "service_hours", lang=lang)

        # -------------------------------------------------------------
        # 2K. Station Difference Intent (Old CBS vs New CBS / Thakkar Bazaar)
        # -------------------------------------------------------------
        if intent == "station_difference":
            msg = {
                "mr-IN": "जुने सीबीएस (मेळा बसस्थानक / Old CBS) हे सिटीलिंक स्थानिक नाशिक शहर बसेसचे मुख्य केंद्र आहे, जिथून नाशिक शहरात आणि त्र्यंबकेश्वर, सिन्नर अशा भागांसाठी बसेस सुटतात. तर नवीन सीबीएस (ठक्कर बाजार / महामार्ग / New CBS) हे एसटी महामंडळाचे (MSRTC) बसस्थानक आहे, जिथून पुणे, मुंबई, धुळे, छत्रपती संभाजीनगर अशा लांब पल्ल्याच्या एसटी बसेस सुटतात. दोन्ही स्थानके साधारण ५०० मीटर अंतरावर आहेत.",
                "hi-IN": "पुराना सीबीएस (CBS / Mela Stand) सिटीलिंक लोकल सिटी बसों का मुख्य डिपो है जहाँ से नाशिक शहर की सभी बसें मिलती हैं। जबकि नया सीबीएस (ठक्कर बाजार / New CBS) MSRTC एसटी बस स्टैंड है जहाँ से पुणे, मुंबई जैसी लंबी दूरी की एसटी बसें चलती हैं। दोनों एक-दूसरे से लगभग 500 मीटर की दूरी पर हैं।",
                "en-IN": "Old CBS (CBS / Mela Stand) is the main hub for CityLinc local intra-city buses. New CBS (Thakkar Bazaar / Mahamarg) is the MSRTC state depot for long-distance inter-city ST buses to Mumbai, Pune, etc. They are approximately 500 meters apart."
            }.get(lang, "Old CBS is for local CityLinc buses; New CBS (Thakkar Bazaar) is for MSRTC inter-city buses.")
            return self._response(msg, "station_difference", lang=lang)

        # -------------------------------------------------------------
        # 2L. Intercity / Out-of-Domain Destination Intent
        # -------------------------------------------------------------
        if intent == "intercity_out_of_domain":
            # Invalidate any prior active city route selection since this journey is outside city network
            ctx.selected_rno = None
            ctx.selected_route_id = None
            ctx.selected_route_name = None
            ctx.route_search_completed = False
            ctx.last_direct_routes = []
            ctx.last_transfer_routes = []
            ctx.destination = None
            ctx.destination_display = None

            from backend.app.services.citylinc_knowledge import detect_intercity_destination
            intercity = detect_intercity_destination(user_text)
            c_name_mr = intercity["display_name_mr"] if intercity else "नाशिकबाहेर"
            c_name_hi = intercity["display_name_hi"] if intercity else "नाशिक से बाहर"
            c_name_en = intercity["display_name_en"] if intercity else "outside Nashik"

            orig_note_mr = f" आपण आपल्या सध्याच्या '{ctx.origin_display or ctx.origin}' ठिकाणाहून सिटीलिंक बसने महामार्ग किंवा सीबीएसला जाऊ शकता." if (ctx.origin or ctx.origin_display) else ""
            orig_note_hi = f" आप अपने वर्तमान स्टॉप '{ctx.origin_display or ctx.origin}' से सिटीलिंक बस लेकर महामार्ग या सीबीएस पहुँच सकते हैं।" if (ctx.origin or ctx.origin_display) else ""
            orig_note_en = f" You can take a local CityLinc bus from your current location '{ctx.origin_display or ctx.origin}' to reach Mahamarg or CBS." if (ctx.origin or ctx.origin_display) else ""

            msg = {
                "mr-IN": (
                    f"मी सिटीलिंक नाशिक बस सेवेचा सहाय्यक आहे. आमची सेवा केवळ नाशिक शहर व महानगरपालिका परिसरापुरती मर्यादित आहे. "
                    f"'{c_name_mr}' साठी सिटीलिंकची थेट बस उपलब्ध नाही. आंतरशहर प्रवासासाठी (Intercity Bus) आपण नाशिकमधील 'महामार्ग बस स्थानक' (मुंबई नाका) "
                    f"किंवा 'नवीन सीबीएस' (ठक्कर बाजार) येथून महाराष्ट्र राज्य परिवहन महामंडळाच्या (MSRTC / एसटी) बसेस घेऊ शकता.{orig_note_mr}"
                ),
                "hi-IN": (
                    f"मैं सिटीलिंक नाशिक बस सेवा का सहायक हूँ। हमारी सेवा केवल नाशिक शहर और महानगर क्षेत्र तक ही सीमित है। "
                    f"'{c_name_hi}' के लिए सिटीलिंक की सीधी बस उपलब्ध नहीं है। अंतरशहर यात्रा के लिए आप नाशिक के 'महामार्ग बस स्टैंड' (मुंबई नाका) "
                    f"या 'नया सीबीएस' (ठक्कर बाजार) से महाराष्ट्र राज्य परिवहन (MSRTC / ST) बसें ले सकते हैं।{orig_note_hi}"
                ),
                "en-IN": (
                    f"I am the CityLinc Nashik bus assistant. Our services operate exclusively within Nashik municipal city limits. "
                    f"CityLinc does not operate direct buses to '{c_name_en}'. For intercity travel, please take Maharashtra State Transport (MSRTC / ST) buses from 'Mahamarg Bus Stand' (Mumbai Naka) or 'New CBS' (Thakkar Bazaar).{orig_note_en}"
                )
            }.get(lang, f"CityLinc operates within Nashik city only. For {c_name_en}, please take MSRTC buses from Mahamarg (Mumbai Naka) or CBS.")

            speech_mr = f"मी सिटीलिंक नाशिक बस सहाय्यक आहे. आमची बस सेवा फक्त नाशिक शहरात धावते. {c_name_mr} साठी सिटीलिंक बस नाही. आंतरशहर प्रवासासाठी महामार्ग बस स्थानक मुंबई नाका किंवा सीबीएस येथून एसटी बस पकडावी."
            speech_hi = f"मैं सिटीलिंक नाशिक बस सहायक हूँ। हमारी सेवा केवल नाशिक शहर में है। {c_name_hi} के लिए महामार्ग बस स्टैंड मुंबई नाका या सीबीएस से एसटी बस लें।"
            speech_en = f"I am CityLinc Nashik bus assistant. We operate only within Nashik city. For {c_name_en}, please take MSRTC buses from Mahamarg Bus Stand Mumbai Naka or CBS."

            spoken_txt = {
                "mr-IN": speech_mr,
                "hi-IN": speech_hi,
                "en-IN": speech_en
            }.get(lang, speech_mr)

            return self._response(
                msg,
                "intercity_out_of_domain",
                lang=lang,
                speech_text=spoken_txt
            )

        # -------------------------------------------------------------
        # 3. Location Declaration ("मी KBT Circle जवळ आहे", "I am at CBS")
        # -------------------------------------------------------------
        if intent == "location_declaration":
            declared_loc = self._extract_single_origin(user_text)
            resolved = route_engine.resolve_place(declared_loc or user_text)
            if not resolved.matched_station_ids:
                resolved = route_engine.resolve_place(user_text)

            loc_raw = declared_loc or (resolved.canonical_name if resolved.canonical_name else user_text.strip())
            # Clean loc_raw if it still contains standing/filler phrases
            loc_raw = re.sub(r'^(?:मी|आम्ही|आपण|मैं|हम|i(?:\x27m|m|\s+am))\s*(?:सध्या|आता|currently|अभी)?\s*', '', loc_raw, flags=re.IGNORECASE)
            loc_raw = re.sub(r'\s*(?:जवळ|येथे|इथे|वर|पाशी|मध्ये|at|near|around|in|के\s+पास|पर|में|पे)\s*(?:उभा|उभी|उभे|थांबलो|थांबले|थांबला|standing|waiting|खड़ा|खड़ी|खड़े|रुका|रुकी)?\s*(?:आहे|आहोत|हाय|हूँ|हैं|है|फक्त)?\s*[\.।\?]?$', '', loc_raw, flags=re.IGNORECASE).strip()

            ctx.current_location = resolved.canonical_name.title() if resolved.canonical_name else loc_raw.title()
            ctx.current_location_display = resolved.display_name or loc_raw
            ctx.current_location_station_ids = resolved.matched_station_ids

            if resolved.matched_station_ids:
                st = location_service.stations_by_id.get(resolved.matched_station_ids[0])
                if st:
                    ctx.current_location_lat = st["lat"]
                    ctx.current_location_lon = st["lon"]
            elif "kbt" in loc_raw.lower() or "केबीटी" in loc_raw:
                ctx.current_location_lat = 20.0097
                ctx.current_location_lon = 73.7658

            # Synchronize origin with current location
            ctx.origin = ctx.current_location
            ctx.origin_display = ctx.current_location_display

            # Check if user explicitly stated physical standing/waiting (fresh starting location declaration)
            has_standing_verb = any(m in user_text.lower() for m in ["उभा", "उभी", "उभे", "थांबलो", "थांबले", "थांबला", "खड़ा", "खड़े", "standing", "waiting"])

            # If user had a destination pending (e.g. said destination first, then declared standing origin)
            if ctx.destination and ctx.destination.lower() != ctx.origin.lower() and (not ctx.route_search_completed or not has_standing_verb):
                return self._handle_route_search(ctx, ctx.origin, ctx.destination, lang=lang, user_text=user_text)

            # Otherwise, after a completed route search, physical standing location starts a fresh query
            if has_standing_verb and ctx.route_search_completed:
                ctx.destination = None
                ctx.destination_display = None
                ctx.route_search_completed = False

            disp_loc = (resolved.display_name_hi if (lang.startswith("hi") and getattr(resolved, "display_name_hi", None)) else (resolved.display_name_mr if (lang.startswith("mr") or lang.startswith("hi")) and resolved.display_name_mr else resolved.display_name)) or loc_raw or ctx.current_location_display
            clean_disp_loc = re.sub(r'\s*\([^)]*\)', '', disp_loc).strip() or disp_loc
            clean_disp_loc = re.sub(r'^(?:मी|आम्ही|आपण|मैं|हम)\s*(?:सध्या|आता|currently|अभी)?\s*', '', clean_disp_loc, flags=re.IGNORECASE)
            clean_disp_loc = re.sub(r'\s*(?:जवळ|येथे|इथे|वर|पाशी|मध्ये|at|near|around|in|के\s+पास|पर|में|पे)\s*(?:उभा|उभी|उभे|थांबलो|थांबले|थांबला|standing|waiting|खड़ा|खड़ी|खड़े|रुका|रुकी)?\s*(?:आहे|आहोत|हाय|हूँ|हैं|है|फक्त)?\s*[\.।\?]?$', '', clean_disp_loc, flags=re.IGNORECASE).strip() or clean_disp_loc

            # Resolve clean localized nearby stops without (U)/(D) or directional tags
            clean_stops = []
            seen_stops = set()
            if resolved.matched_station_ids:
                for sid in resolved.matched_station_ids:
                    nm = stops_registry.get_localized_station_name(sid, lang)
                    nm_clean = re.sub(r'\s*\([UDud]\)', '', nm)
                    nm_clean = re.sub(r'\s*\([^)]*\)', '', nm_clean).strip()
                    if nm_clean and nm_clean.lower() not in seen_stops:
                        seen_stops.add(nm_clean.lower())
                        clean_stops.append(nm_clean)
                        if len(clean_stops) >= 2:
                            break
            if not clean_stops and resolved.sample_stops:
                for s in resolved.sample_stops:
                    s_clean = re.sub(r'\s*\([UDud]\)', '', s)
                    s_clean = re.sub(r'\s*\([^)]*\)', '', s_clean).strip()
                    if s_clean and s_clean.lower() not in seen_stops:
                        seen_stops.add(s_clean.lower())
                        clean_stops.append(s_clean)
                        if len(clean_stops) >= 2:
                            break

            stops_sample = ", ".join(clean_stops) if clean_stops else ""

            if stops_sample:
                msg = {
                    "mr-IN": f"समजले, तुम्ही सध्या {clean_disp_loc} जवळ आहात (जवळचे थांबे: {stops_sample}). तुम्हाला कोठे जायचे आहे ते सांगा.",
                    "hi-IN": f"समझ गया, आप अभी {clean_disp_loc} के पास हैं (निकटतम स्टॉप: {stops_sample})। आपको कहाँ जाना है?",
                    "en-IN": f"Got it! You are currently near {clean_disp_loc} (nearby stops: {stops_sample}). Where would you like to travel?"
                }.get(lang, f"Current location noted: {clean_disp_loc}.")
            else:
                msg = {
                    "mr-IN": f"समजले, तुम्ही सध्या {clean_disp_loc} जवळ आहात. तुम्हाला कोठे जायचे आहे ते सांगा.",
                    "hi-IN": f"समझ गया, आप अभी {clean_disp_loc} के पास हैं। आपको कहाँ जाना है?",
                    "en-IN": f"Got it! You are currently near {clean_disp_loc}. Where would you like to travel?"
                }.get(lang, f"Current location noted: {clean_disp_loc}.")

            speech_msg = msg

            return self._response(msg, "location_declaration", speech_text=speech_msg, lang=lang)

        # -------------------------------------------------------------
        # 3B. Travel Duration & Arrival ETA Intent
        # -------------------------------------------------------------
        if intent == "travel_duration_eta":
            parsed_od = self._extract_origin_destination(user_text)
            orig = None
            dest = None
            if parsed_od:
                orig, dest = parsed_od
            else:
                dest = self._extract_single_destination(user_text) or ctx.destination
                orig = self._extract_single_origin(user_text) or ctx.origin or "CBS"

            # Parse specified departure time (e.g. "१२ वाजता")
            dep_mins = parse_natural_departure_time(user_text)
            now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
            cur_mins = now_ist.hour * 60 + now_ist.minute

            s_res = route_engine.search_routes(orig or "CBS", dest or "Nashik Road")
            dist_km = 9.5
            o_disp = orig or "सीबीएस"
            d_disp = dest or "नाशिक रोड"
            if s_res.success:
                dist_km = s_res.fare_estimate.get("distance_km", 9.5) if s_res.fare_estimate else 9.5
                o_disp = s_res.origin.display_name
                d_disp = s_res.destination.display_name

            clean_o = re.sub(r'\s*\([^)]*\)', '', o_disp).split('/')[0].strip() or o_disp
            clean_d = re.sub(r'\s*\([^)]*\)', '', d_disp).split('/')[0].strip() or d_disp
            if lang.startswith("mr"):
                if "cbs" in clean_o.lower(): clean_o = "सीबीएस"
                if "nashik road" in clean_o.lower(): clean_o = "नाशिक रोड"
                if "cbs" in clean_d.lower(): clean_d = "सीबीएस"
                if "nashik road" in clean_d.lower(): clean_d = "नाशिक रोड"

            # Nashik city bus average duration calculation (~20 km/h in city traffic)
            duration_mins = max(10, round((dist_km / 20.0) * 60))
            min_dur = max(10, duration_mins - 3)
            max_dur = duration_mins + 5

            ref_mins = dep_mins if dep_mins is not None else cur_mins
            arr_min_time = (ref_mins + min_dur) % 1440
            arr_max_time = (ref_mins + max_dur) % 1440

            def fmt_time(m_val: int) -> str:
                h = m_val // 60
                m = m_val % 60
                h_12 = h if (h == 12 or h == 0) else (h % 12)
                h_12 = 12 if h_12 == 0 else h_12
                if m == 0:
                    return f"{h_12} वाजता"
                elif m == 30:
                    return f"साडे {h_12}"
                return f"{h_12}:{m:02d}"

            time_prefix = f"{fmt_time(ref_mins)}ची बस " if dep_mins is not None else "बस "
            arr_str_mr = f"{fmt_time(arr_min_time)} ते {fmt_time(arr_max_time)} या दरम्यान"

            msg_mr = f"{clean_o} ते {clean_d} प्रवासाला साधारण {min_dur} ते {max_dur} मिनिटे लागतात. {time_prefix}अंदाजे {arr_str_mr} पोहोचेल."
            msg_hi = f"{clean_o} से {clean_d} यात्रा में लगभग {min_dur} से {max_dur} मिनट लगेंगे। {time_prefix}लगभग {fmt_time(arr_min_time)} तक पहुंचेगी।"
            msg_en = f"Travel from {clean_o} to {clean_d} takes about {min_dur} to {max_dur} minutes, arriving around {fmt_time(arr_max_time)}."

            msg = {"mr-IN": msg_mr, "hi-IN": msg_hi, "en-IN": msg_en}.get(lang, msg_mr)
            return self._response(msg, "travel_duration_eta", lang=lang)

        # -------------------------------------------------------------
        # 3C. In-Memory Hybrid Policy Retrieval Check (< 1ms zero-latency)
        # Matches: passes, payments, luggage, helpline, operating hours, concessions, CBS distinction
        # Supports multi-turn active domain entity and category inheritance
        # -------------------------------------------------------------
        from backend.app.services.hybrid_policy_engine import hybrid_policy_engine
        policy_res = hybrid_policy_engine.match(
            user_text,
            language=lang,
            active_domain_entities=ctx.active_domain_entities,
            active_category=ctx.active_policy_category,
            context=ctx
        )
        if policy_res.matched and policy_res.handled_deterministically and policy_res.answer_text:
            parsed_od = self._extract_origin_destination(user_text)
            has_pass = self.is_genuine_bus_pass_query(user_text)
            if (ctx.origin and ctx.destination) and not has_pass and policy_res.category in ("pass_pricing", "pass_issuance", "pass_lifecycle"):
                # Active origin-destination journey exists and user did not inquire about bus pass;
                # do not let pass policy clobber point-to-point journey fare computation.
                pass
            elif not parsed_od:
                logger.info(f"[ContextEngine] Policy Hybrid Engine Matched: {policy_res.policy_id} (conf={policy_res.confidence})")
                ctx.active_policy_category = policy_res.category
                ents = [policy_res.category, policy_res.intent or ""]
                pid_l = (policy_res.policy_id or "").lower()
                int_l = (policy_res.intent or "").lower()
                if "day" in int_l or "day" in pid_l:
                    ents.extend(["day_pass", "1_day"])
                elif "student" in int_l or "student" in pid_l:
                    ents.extend(["student", "student_pass"])
                elif "monthly" in int_l or "monthly" in pid_l:
                    ents.extend(["monthly", "monthly_pass"])
                ctx.active_domain_entities = ents
                mapped_intent = "fare" if policy_res.category in ("pass_issuance", "pass_pricing", "pass_lifecycle") else (policy_res.intent or "fare")
                ctx.last_intent = mapped_intent
                ctx.last_response_text = policy_res.answer_text
                return self._response(
                    policy_res.answer_text,
                    mapped_intent,
                    lang=lang,
                    speech_text=policy_res.answer_text
                )

        # -------------------------------------------------------------
        # 4. Hospital Count Query
        # -------------------------------------------------------------
        if intent == "hospital_count":
            total_count = len(location_service.hospital_entities)
            hosp_samples = ", ".join([h["name_mr" if lang == "mr-IN" else "name_en"] for h in location_service.hospital_entities[:5]])
            msg = {
                "mr-IN": f"सिटीलिंक अधिकृत ट्रॅन्झिट नोंदणीत एकूण {total_count} प्रमुख पडताळलेली रुग्णालये समाविष्ट आहेत (उदा. {hosp_samples}). ही सिटीलिंक बस थांब्यांशी थेट जोडलेली प्रमुख रुग्णालये आहेत, शहरातील सर्व खाजगी क्लिनिकची एकूण संख्या नाही.",
                "hi-IN": f"सिटीलिंक आधिकारिक ट्रांजिट रजिस्ट्री में कुल {total_count} सत्यापित अस्पताल शामिल हैं (जैसे {hosp_samples})। यह बस सेवा से जुड़े प्रमुख अस्पतालों की संख्या है, शहर के सभी निजी क्लीनिकों की नहीं।",
                "en-IN": f"The CityLinc verified transit registry includes {total_count} verified physical hospital entities across Nashik (including {hosp_samples}). Note that this represents CityLinc transit-linked hospitals with verified bus stops, not the total count of all private clinics in the city."
            }.get(lang, f"There are {total_count} verified hospitals in the CityLinc registry.")
            return self._response(msg, "hospital_count", lang=lang)

        # -------------------------------------------------------------
        # 5. Nearby Hospital Query
        # -------------------------------------------------------------
        if intent == "nearby_hospital":
            user_lat = ctx.current_location_lat
            user_lon = ctx.current_location_lon
            loc_label = ctx.current_location_display or ctx.current_location or "तुमचे ठिकाण"

            # Check if user mentioned an origin place directly in this query
            # Sort aliases by max length descending to match specific long phrases first
            sorted_alias_items = sorted(
                LOCATION_ALIASES.items(),
                key=lambda item: max(len(al) for al in item[1]),
                reverse=True
            )
            for canon_key, alias_list in sorted_alias_items:
                if any(al in user_text.lower() for al in alias_list):
                    resolved = route_engine.resolve_place(canon_key)
                    if resolved.matched_station_ids:
                        st = location_service.stations_by_id.get(resolved.matched_station_ids[0])
                        if st:
                            user_lat, user_lon = st["lat"], st["lon"]
                            loc_label = resolved.display_name
                            ctx.current_location = resolved.canonical_name.title() if resolved.canonical_name else canon_key.title()
                            ctx.current_location_display = resolved.display_name
                            ctx.current_location_lat = user_lat
                            ctx.current_location_lon = user_lon
                            break
                    elif "kbt" in canon_key.lower():
                        user_lat, user_lon = 20.0097, 73.7658
                        loc_label = resolved.display_name or "केबीटी सर्कल (KBT Circle)"
                        ctx.current_location = "KBT Circle"
                        ctx.current_location_display = loc_label
                        ctx.current_location_lat = user_lat
                        ctx.current_location_lon = user_lon
                        break

            if user_lat and user_lon:
                nearest = location_service.get_nearest_hospital(user_lat, user_lon)
                if nearest:
                    ctx.selected_hospital_id = nearest["hospital_id"]
                    ctx.selected_hospital_name = nearest["name_en"]
                    dist_km = nearest.get("distance_from_user_km", 1.0)
                    h_name = nearest["name_mr" if lang == "mr-IN" else "name_en"]
                    p_stop = nearest.get("primary_stop", {})
                    stop_name = p_stop.get("name", "जवळच्या थांब्यावर")

                    msg = {
                        "mr-IN": f"{loc_label} पासून सर्वात जवळचे पडताळलेले रुग्णालय '{h_name}' आहे (अंदाजे {dist_km} किमी). जाण्यासाठी '{stop_name}' थांब्यावर उतरावे.",
                        "hi-IN": f"{loc_label} के सबसे पास का सत्यापित अस्पताल '{h_name}' है (लगभग {dist_km} किमी)। वहाँ जाने के लिए '{stop_name}' स्टॉप पर उतरें।",
                        "en-IN": f"The closest verified hospital to {loc_label} is '{h_name}' (approx. {dist_km} km away). Alight at '{stop_name}' stop."
                    }.get(lang, f"Nearest hospital: {h_name} ({dist_km} km).")

                    map_action = {
                        "action": "highlight_hospital",
                        "hospital_id": nearest["hospital_id"],
                        "hospital_name": nearest["name_en"],
                        "physical_coordinates": nearest["physical_coordinates"],
                        "primary_stop": p_stop,
                        "linked_stops": nearest.get("linked_bus_stops", [])
                    }
                    return self._response(msg, "nearby_hospital", map_action=map_action, lang=lang)

            # If user location is unknown, prompt user to specify their location
            prompt_msg = {
                "mr-IN": "तुम्हाला कोणत्या भागातून किंवा थांब्यावरून जवळचे रुग्णालय हवे आहे? कृपया तुमचे ठिकाण सांगा (उदा. केबीटी सर्कल, सीबीएस, सातपूर, नाशिक रोड).",
                "hi-IN": "आप किस क्षेत्र या स्टॉप के पास का अस्पताल जानना चाहते हैं? कृपया अपना स्थान बताएं (उदा. केबीटी सर्कल, सीबीएस, सातपुर)।",
                "en-IN": "Which area or bus stop are you currently near? Please specify your location (e.g., KBT Circle, CBS, Satpur, Nashik Road) to find the nearest hospital."
            }.get(lang, "Please specify your current location.")
            return self._response(prompt_msg, "nearby_hospital", lang=lang)

        # -------------------------------------------------------------
        # 6. Hospital Distance Query
        # -------------------------------------------------------------
        if intent == "hospital_distance":
            nav_res = location_service.get_hospital_navigation(user_text)
            if not nav_res.get("resolved") and ctx.selected_hospital_id:
                nav_res = location_service.get_hospital_navigation(ctx.selected_hospital_id)

            if nav_res.get("resolved"):
                h_name = nav_res["name_mr" if lang == "mr-IN" else "name_en"]
                p_stop = nav_res.get("primary_alighting_stop", {})
                walk_m = p_stop.get("approx_walk_distance_m", 50)
                stop_name = p_stop.get("name", "बस थांबा")

                transit_dist_str = ""
                if ctx.current_location_lat and ctx.current_location_lon:
                    coords = nav_res.get("physical_coordinates", {})
                    if coords.get("lat") and coords.get("lon"):
                        u_dist = location_service.haversine_distance_km(ctx.current_location_lat, ctx.current_location_lon, coords["lat"], coords["lon"])
                        transit_dist_str = f" ({ctx.current_location} पासून अंतर अंदाजे {u_dist} किमी)"

                msg = {
                    "mr-IN": f"{h_name}{transit_dist_str}: '{stop_name}' बस थांब्यावरून रुग्णालयाच्या मुख्य प्रवेशद्वारापर्यंत अंदाजे {walk_m} मीटर चालण्याचे अंतर आहे.",
                    "hi-IN": f"{h_name}: '{stop_name}' बस स्टॉप से अस्पताल के मुख्य गेट तक लगभग {walk_m} मीटर पैदल दूरी है।",
                    "en-IN": f"For {nav_res['name_en']}: The walking distance from '{stop_name}' bus stop to the hospital main entrance is approximately {walk_m} meters."
                }.get(lang, f"Walking distance is approx. {walk_m} meters from {stop_name}.")

                return self._response(msg, "hospital_distance", lang=lang)

        # -------------------------------------------------------------
        # 7. Hospital Navigation Query
        # -------------------------------------------------------------
        if intent == "hospital_navigation":
            nav_res = location_service.get_hospital_navigation(user_text)
            if not nav_res.get("resolved") and ctx.selected_hospital_id:
                nav_res = location_service.get_hospital_navigation(ctx.selected_hospital_id)

            if nav_res.get("resolved"):
                ctx.selected_hospital_id = nav_res["hospital_id"]
                ctx.selected_hospital_name = nav_res["name_en"]
                h_name = nav_res["name_mr" if lang == "mr-IN" else "name_en"]
                p_stop = nav_res.get("primary_alighting_stop", {})
                stop_name = p_stop.get("name", "जवळच्या थांब्यावर")
                walk_m = p_stop.get("approx_walk_distance_m", 50)
                routes_sample = ", ".join(nav_res.get("direct_routes", [])[:6])

                # Provide transit routing if current location is known
                transit_route_msg = ""
                if ctx.current_location:
                    journey = route_engine.search_routes(ctx.current_location, stop_name)
                    if journey.success:
                        if journey.direct_routes:
                            dr = journey.direct_routes[0]
                            transit_route_msg = f" {ctx.current_location} वरून थेट मार्ग {dr.rno} ({dr.route_name}) ने '{dr.boarding_stop.name}' वरून बसावे."
                        elif journey.transfer_routes:
                            tr = journey.transfer_routes[0]
                            transit_route_msg = f" {ctx.current_location} वरून थेट बस नाही. तुम्ही {tr.interchange_hub_mr if lang == 'mr-IN' else tr.interchange_hub} येथे बस बदलू शकता (मार्ग {tr.leg1.rno} ने '{tr.transfer_stop_name}' ला जा व तेथून मार्ग {tr.leg2.rno} घ्या)."

                msg = {
                    "mr-IN": f"{h_name} ला जाण्यासाठी '{stop_name}' थांब्यावर उतरावे (प्रवेशद्वारापासून अंदाजे {walk_m} मीटर चालणे).{transit_route_msg} या थांब्यावरून धावणाऱ्या प्रमुख बसेस: {routes_sample}.",
                    "hi-IN": f"{h_name} जाने के लिए '{stop_name}' स्टॉप पर उतरें (अस्पताल के मुख्य गेट से लगभग {walk_m} मीटर पैदल)। मुख्य बसें: {routes_sample}।",
                    "en-IN": f"To reach {nav_res['name_en']}, alight at '{stop_name}' (approx. {walk_m}m walk to hospital main entrance). Passing routes: {routes_sample}."
                }.get(lang, f"Alight at {stop_name}.")

                map_action = {
                    "action": "highlight_hospital",
                    "hospital_id": nav_res["hospital_id"],
                    "hospital_name": nav_res["name_en"],
                    "physical_coordinates": nav_res["physical_coordinates"],
                    "primary_stop": p_stop,
                    "linked_stops": nav_res.get("linked_stops", [])
                }
                return self._response(msg, "hospital_navigation", map_action=map_action, lang=lang)

        # -------------------------------------------------------------
        # 7B. Route Confirmation Intent (P0.1)
        # e.g., "ही बस केबीटी सर्कलवरून पण जाते ना?", "Does this bus stop at CBS?"
        # -------------------------------------------------------------
        if intent == "route_confirmation":
            conf_stop = self._extract_confirmation_stop(user_text)

            # If no active route in session
            if not ctx.selected_route_id and not ctx.selected_rno:
                msg = {
                    "mr-IN": "सध्या कोणताही बस मार्ग निवडलेला नाही. कृपया तुम्हाला कोणत्या मार्गाबद्दल किंवा ठिकाणाबद्दल विचारायचे आहे ते सांगा.",
                    "hi-IN": "वर्तमान में कोई बस रूट सक्रिय नहीं है। कृपया बताएं कि आप किस रूट या स्थान के बारे में जानना चाहते हैं।",
                    "en-IN": "There is no active bus route currently selected. Please specify which route or destination you would like to ask about."
                }.get(lang, "No active route currently selected.")
                return self._response(msg, "route_confirmation", lang=lang)

            # Active route exists: verify whether conf_stop is on the active route
            active_rno = ctx.selected_rno or "निवडलेला मार्ग"
            active_rname = ctx.selected_route_name or ""
            target_stop_raw = conf_stop or user_text

            r_obj = None
            if ctx.selected_route_id:
                for r in knowledge_service.routes:
                    if r.get("routeid") == ctx.selected_route_id:
                        r_obj = r
                        break
            if not r_obj and ctx.selected_rno:
                for r in knowledge_service.routes:
                    if str(r.get("rno", "")).strip().upper() == str(ctx.selected_rno).strip().upper():
                        r_obj = r
                        break

            is_served = False
            matched_stop_name = target_stop_raw

            if r_obj:
                res_stop = route_engine.resolve_place(target_stop_raw)
                target_ids = set(res_stop.matched_station_ids)
                route_st_ids = {s.get("stationid") for s in r_obj.get("stops", [])}
                route_st_names_low = [s.get("stationname", "").lower() for s in r_obj.get("stops", [])]

                if target_ids and target_ids.intersection(route_st_ids):
                    is_served = True
                    matched_stop_name = res_stop.display_name
                elif any(target_stop_raw.lower() in sn for sn in route_st_names_low):
                    is_served = True
                    matched_stop_name = res_stop.display_name or target_stop_raw
                else:
                    for st in r_obj.get("stops", []):
                        sn = st.get("stationname", "")
                        if target_stop_raw.lower() in sn.lower():
                            is_served = True
                            matched_stop_name = sn
                            break

            if is_served:
                msg = {
                    "mr-IN": f"होय, मार्ग {active_rno} ({active_rname}) हा '{matched_stop_name}' थांब्यावरून जातो.",
                    "hi-IN": f"हाँ, रूट {active_rno} ({active_rname}) '{matched_stop_name}' स्टॉप से होकर जाता है।",
                    "en-IN": f"Yes, Route {active_rno} ({active_rname}) does serve '{matched_stop_name}' stop."
                }.get(lang, f"Yes, Route {active_rno} serves {matched_stop_name}.")
            else:
                msg = {
                    "mr-IN": f"नाही, मार्ग {active_rno} हा '{matched_stop_name}' थांब्यावरून जात नाही.",
                    "hi-IN": f"नहीं, रूट {active_rno} '{matched_stop_name}' स्टॉप से होकर नहीं जाता है।",
                    "en-IN": f"No, Route {active_rno} does not serve '{matched_stop_name}'."
                }.get(lang, f"No, Route {active_rno} does not serve {matched_stop_name}.")

            # Crucial: Preserves session active journey state without resetting
            return self._response(msg, "route_confirmation", lang=lang)

        # -------------------------------------------------------------
        # 7C. Journey Follow-Up Queries (Alighting Stop, Transfer Next Bus, Duration)
        # -------------------------------------------------------------
        u_low = user_text.lower()
        alight_patterns = [
            r'(?:कुठे|कुठं|कोणत्या\s*थांब्यावर)\s*(?:उतरायचं|उतरायचंय|उतरावे|उतरायचे)',
            r'(?:उतरायचं|उतरायचंय|उतरावे|उतरायचे)\s*(?:कुठे|कुठं)',
            r'\b(?:where\s+to\s+(?:get\s+off|alight))\b',
            r'(?:कहाँ\s*उतरना|कहाँ\s*उतरें|उतरना\s*कहाँ)'
        ]
        if any(re.search(p, u_low) for p in alight_patterns):
            if ctx.last_direct_routes:
                dr = ctx.last_direct_routes[0]
                msg = {
                    "mr-IN": f"तुम्ही '{dr['alighting_stop']['name']}' थांब्यावर उतरावे.",
                    "hi-IN": f"आप '{dr['alighting_stop']['name']}' स्टॉप पर उतरें।",
                    "en-IN": f"You should alight at '{dr['alighting_stop']['name']}' stop."
                }.get(lang, f"Alight at {dr['alighting_stop']['name']}.")
                return self._response(msg, "journey_followup", lang=lang)
            elif ctx.last_transfer_routes:
                tr = ctx.last_transfer_routes[0]
                msg = {
                    "mr-IN": f"प्रथम {tr['interchange_hub_mr']} येथील '{tr['transfer_stop_name']}' थांब्यावर उतरावे आणि तेथून मार्ग {tr['leg2']['rno']} घेऊन अंतिम '{tr['leg2']['alighting_stop']['name']}' थांब्यावर उतरावे.",
                    "hi-IN": f"पहले {tr['interchange_hub']} पर '{tr['transfer_stop_name']}' स्टॉप पर उतरें और फिर रूट {tr['leg2']['rno']} से '{tr['leg2']['alighting_stop']['name']}' पर उतरें।",
                    "en-IN": f"First alight at '{tr['transfer_stop_name']}' ({tr['interchange_hub']}) and then take Route {tr['leg2']['rno']} to alight at '{tr['leg2']['alighting_stop']['name']}'."
                }.get(lang, f"Alight at {tr['transfer_stop_name']}.")
                return self._response(msg, "journey_followup", lang=lang)

        if any(w in u_low for w in ["तिथून पुढची बस", "तिथून कोणती बस", "पुढची बस कोणती", "वहाँ से अगली बस", "next bus from there"]):
            if ctx.last_transfer_routes:
                tr = ctx.last_transfer_routes[0]
                dep_time = tr['leg2'].get('departure_time') or 'वेळापत्रकानुसार'
                msg = {
                    "mr-IN": f"तिथून ({tr['interchange_hub_mr']}) पुढील जोडणी बस मार्ग {tr['leg2']['rno']} ({tr['leg2']['route_name']}) ही {dep_time} वाजता आहे, जी '{tr['leg2']['alighting_stop']['name']}' पर्यंत जाते.",
                    "hi-IN": f"वहाँ से ({tr['interchange_hub']}) अगली बस रूट {tr['leg2']['rno']} ({tr['leg2']['route_name']}) {dep_time} बजे है, जो '{tr['leg2']['alighting_stop']['name']}' तक जाती है।",
                    "en-IN": f"From there ({tr['interchange_hub']}), the connecting bus is Route {tr['leg2']['rno']} ({tr['leg2']['route_name']}) departing at {dep_time} towards '{tr['leg2']['alighting_stop']['name']}'."
                }.get(lang, f"Connecting bus is Route {tr['leg2']['rno']}.")
                return self._response(msg, "journey_followup", lang=lang)

        if any(w in u_low for w in ["किती वेळ लागेल", "वेळ किती लागेल", "how much time", "how long will it take", "कितना समय लगेगा"]):
            if ctx.last_direct_routes:
                dur = ctx.last_direct_routes[0].get('duration_mins', 25)
                msg = {
                    "mr-IN": f"या थेट प्रवासासाठी अंदाजे {dur} मिनिटे लागतील.",
                    "hi-IN": f"इस सीधी यात्रा में लगभग {dur} मिनट लगेंगे।",
                    "en-IN": f"This direct journey will take approximately {dur} minutes."
                }.get(lang, f"Journey will take approx. {dur} minutes.")
                return self._response(msg, "journey_followup", lang=lang)
            elif ctx.last_transfer_routes:
                dur = ctx.last_transfer_routes[0].get('total_duration_mins', 45)
                msg = {
                    "mr-IN": f"बस बदलणे आणि प्रवासासह एकूण अंदाजे {dur} मिनिटे लागतील.",
                    "hi-IN": f"बस बदलने और यात्रा सहित कुल लगभग {dur} मिनट लगेंगे।",
                    "en-IN": f"Total journey with transfer will take approximately {dur} minutes."
                }.get(lang, f"Journey will take approx. {dur} minutes.")
                return self._response(msg, "journey_followup", lang=lang)

        # -------------------------------------------------------------
        # 7D. Negation & Mid-Conversation Correction Handling
        # -------------------------------------------------------------
        corr_type, old_entity, new_entity = self._extract_negation_correction(user_text, ctx)
        if corr_type == "dest" and new_entity:
            known_origin = ctx.origin or ctx.current_location
            if known_origin:
                return self._handle_route_search(ctx, known_origin, new_entity, lang=lang, user_text=user_text)
            else:
                ctx.destination = new_entity
                msg = {
                    "mr-IN": f"समजले, गंतव्य बदलून {new_entity} केले आहे. कृपया तुम्ही कोणत्या थांब्यावरून प्रवास सुरू करणार आहात ते सांगा.",
                    "hi-IN": f"समझ गया, गंतव्य बदलकर {new_entity} किया गया है। कृपया बताएं कि आप किस स्टॉप से यात्रा शुरू करेंगे।",
                    "en-IN": f"Understood, destination updated to {new_entity}. Where will you be boarding or starting your journey from?"
                }.get(lang, f"Starting point needed for {new_entity}.")
                return self._response(msg, "route_search", lang=lang)
        elif corr_type == "origin" and new_entity:
            if ctx.destination:
                return self._handle_route_search(ctx, new_entity, ctx.destination, lang=lang, user_text=user_text)
            else:
                ctx.origin = new_entity
                msg = {
                    "mr-IN": f"समजले, सुरुवातीचा थांबा बदलून {new_entity} केला आहे. तुम्हाला कोठे जायचे आहे ते सांगा.",
                    "hi-IN": f"समझ गया, प्रारंभिक स्टॉप बदलकर {new_entity} किया गया है। आपको कहाँ जाना है बताएं।",
                    "en-IN": f"Understood, starting point updated to {new_entity}. Where would you like to travel to?"
                }.get(lang, f"Destination needed from {new_entity}.")
                return self._response(msg, "route_search", lang=lang)

        # -------------------------------------------------------------
        # 8. Origin-Destination Route Search & Multi-turn Slots (P0.2 & P1.1)
        # -------------------------------------------------------------
        parsed_od = self._extract_origin_destination(user_text) if intent != "general" else None
        if parsed_od:
            orig_raw, dest_raw = parsed_od
            return self._handle_route_search(ctx, orig_raw, dest_raw, lang=lang, user_text=user_text)

        # Single-slot Destination ("मला तपोवन जायचंय", "Take me to Nashik Road")
        dest_only = self._extract_single_destination(user_text)
        if dest_only:
            known_origin = ctx.origin or ctx.current_location
            if known_origin:
                # Safety check: if dest_only resolves to the exact same station cluster as known_origin,
                # avoid setting origin and destination to the same stop (which causes "तुम्ही आधीच त्या ठिकाणी आहात").
                res_d = route_engine.resolve_place(dest_only)
                res_o = route_engine.resolve_place(known_origin)
                if res_d.matched_station_ids and res_o.matched_station_ids and set(res_d.matched_station_ids) == set(res_o.matched_station_ids):
                    logger.info(f"dest_only '{dest_only}' resolved to same stations as known_origin '{known_origin}'. Bypassing false same-place destination overwrite.")
                else:
                    return self._handle_route_search(ctx, known_origin, dest_only, lang=lang, user_text=user_text)
            else:
                ctx.destination = dest_only
                msg = {
                    "mr-IN": f"समजले, तुम्हाला {dest_only} ला जायचे आहे. कृपया तुम्ही कोणत्या थांब्यावरून किंवा भागातून प्रवास सुरू करणार आहात ते सांगा.",
                    "hi-IN": f"समझ गया, आपको {dest_only} जाना है। कृपया बताएं कि आप किस स्टॉप या स्थान से यात्रा शुरू करेंगे।",
                    "en-IN": f"Got it, you want to reach {dest_only}. Where will you be boarding or starting your journey from?"
                }.get(lang, f"Starting point needed for destination {dest_only}.")
                return self._response(msg, "route_search", lang=lang)

        # Single-slot Origin update ("आता मी द्वारका येथे आहे", "I am now at CBS")
        orig_only = self._extract_single_origin(user_text)
        if orig_only and ctx.destination:
            return self._handle_route_search(ctx, orig_only, ctx.destination, lang=lang, user_text=user_text)

        # Check if user asked which buses stop at a place (e.g. "मुक्तीधामजवळ कोणती बस थांबते?")
        if any(w in user_text for w in ["कोणती बस थांबते", "कोणती गाडी थांबते", "कोणत्या बसेस", "कोणत्या गाड्या", "थांबते", "रुकती है"]):
            cand_place = route_engine.resolve_place(user_text)
            if cand_place.matched_station_ids:
                sids = set(cand_place.matched_station_ids)
                passing_rnos = sorted(list({r.get("rno") for r in knowledge_service.routes for s in r.get("stops", []) if s.get("stationid") in sids and r.get("rno")}))
                if passing_rnos:
                    sample_rnos = ", ".join(passing_rnos[:4])
                    more = f" आणि इतर {len(passing_rnos)-4} मार्ग" if len(passing_rnos) > 4 else ""
                    msg = {
                        "mr-IN": f"{cand_place.display_name} येथे थांबणारे प्रमुख बस मार्ग: {sample_rnos}{more}. तुम्हाला कोठे प्रवास करायचा आहे?",
                        "hi-IN": f"{cand_place.display_name} पर रुकने वाले मुख्य बस रूट: {sample_rnos}{more}। आपको कहाँ जाना है?",
                        "en-IN": f"Main routes serving {cand_place.display_name}: Routes {sample_rnos}{more}. Where would you like to travel?"
                    }.get(lang, f"Routes serving {cand_place.display_name}: {sample_rnos}.")
                    return self._response(msg, "stops", lang=lang)

        # Contextual bare stop slot-filling when waiting for origin or destination
        resolved_bare = route_engine.resolve_place(user_text)
        if resolved_bare.matched_station_ids:
            bare_clean = resolved_bare.canonical_name.title()
            if ctx.destination and not ctx.origin:
                return self._handle_route_search(ctx, bare_clean, ctx.destination, lang=lang, user_text=user_text)
            elif ctx.origin and not ctx.destination:
                return self._handle_route_search(ctx, ctx.origin, bare_clean, lang=lang, user_text=user_text)
            elif not ctx.origin and not ctx.destination:
                # If query indicates destination direction (e.g. 'त्र्यंबकला', 'to Trimbak', 'मला त्र्यंबक')
                is_dest_direction = (
                    bool(re.search(r'([a-zA-Z0-9\u0900-\u097F]+?)(?:ला|कडे|पर्यंत)(?:[\s\?\.!,]|$)', user_text)) or
                    any(w in user_text for w in ["जायचे", "जायचं", "जाना है", "जाण्यासाठी", "कधी हाय", "गाडी कधी", "बस कधी", "बस आहे का", "गाडी जाते", "बस जाते"])
                ) and not bool(re.search(r'(?:वरून|पा(?:सू|सु)न|तून|हून|कडून|\b(?:से|se)\b)', user_text))
                if is_dest_direction:
                    ctx.destination = resolved_bare.canonical_name.title()
                    ctx.destination_display = resolved_bare.display_name
                    msg = {
                        "mr-IN": f"समजले, तुम्हाला {ctx.destination_display} ला जायचे आहे. कृपया तुम्ही कोणत्या थांब्यावरून किंवा भागातून प्रवास सुरू करणार आहात ते सांगा.",
                        "hi-IN": f"समझ गया, आपको {ctx.destination_display} जाना है। कृपया बताएं कि आप किस स्टॉप से यात्रा शुरू करेंगे।",
                        "en-IN": f"Understood, your destination is {ctx.destination_display}. Where will you be boarding or starting your journey from?"
                    }.get(lang, f"Destination is {ctx.destination_display}. Where are you starting from?")
                    return self._response(msg, "route_search", lang=lang)
                else:
                    # Standalone stop query with no context yet (Test Case D & E)
                    ctx.origin = resolved_bare.canonical_name.title()
                    ctx.origin_display = resolved_bare.display_name
                    msg = {
                        "mr-IN": f"समजले, तुम्ही {ctx.origin_display} येथून प्रवास सुरू करणार आहात. तुम्हाला कोठे जायचे आहे? (उदा. Nashik Road, Panchavati, Cbs).",
                        "hi-IN": f"समझ गया, आप {ctx.origin_display} से यात्रा शुरू कर रहे हैं। आपको कहाँ जाना है? (जैसे Nashik Road, Panchavati, Cbs)।",
                        "en-IN": f"Understood, starting from {ctx.origin_display}. Where would you like to travel to? (e.g., Nashik Road, Panchavati, Cbs)."
                    }.get(lang, f"Starting from {ctx.origin_display}. Where would you like to go?")
                    return self._response(msg, "route_search", lang=lang)
            elif ctx.origin and ctx.destination:
                ctx.destination = resolved_bare.canonical_name.title()
                ctx.destination_display = resolved_bare.display_name
                return self._handle_route_search(ctx, ctx.origin, ctx.destination, lang=lang, user_text=user_text)

        # Standalone Route Number Query (e.g. "मार्ग १०१", "Route 201")
        standalone_rno = self._extract_route_number(user_text)
        if standalone_rno and standalone_rno in knowledge_service.known_rnos and not parsed_od and not dest_only and intent not in ("next_bus", "timetable"):
            ctx.selected_rno = standalone_rno
            r_list = knowledge_service.routes_by_number.get(standalone_rno, [])
            r_name = r_list[0].get("routename", "") if r_list else ""
            n_stops = len(r_list[0].get("stops", [])) if r_list else 0
            msg = {
                "mr-IN": f"मार्ग {standalone_rno} ({r_name}): या मार्गावर एकूण {n_stops} थांबे आहेत. आपल्याला या मार्गाची वेळ, थांबे किंवा प्रवासाचा मार्ग जाणून घ्यायचा आहे का?",
                "hi-IN": f"रूट {standalone_rno} ({r_name}): इस रूट पर कुल {n_stops} स्टॉप हैं। क्या आप इस रूट का समय या स्टॉप जानना चाहते हैं?",
                "en-IN": f"Route {standalone_rno} ({r_name}) serves {n_stops} stops. Would you like to check its timetable schedule or stops?"
            }.get(lang, f"Route {standalone_rno} ({r_name}) has {n_stops} stops.")
            return self._response(msg, "route_search", lang=lang)

        # -------------------------------------------------------------
        # 9. Next Bus & Timetable Queries
        # -------------------------------------------------------------
        if intent in ("next_bus", "timetable"):
            rno_in_text = self._extract_route_number(user_text)
            target_r = rno_in_text or (ctx.selected_rno if ctx.selected_rno and ctx.selected_rno in knowledge_service.known_rnos else None)
            if not target_r and ctx.selected_route_id:
                r_info = knowledge_service.routes_by_id.get(ctx.selected_route_id, {})
                target_r = r_info.get("routeno") or r_info.get("route_number")
            if not target_r and ctx.last_transfer_routes:
                tr0 = ctx.last_transfer_routes[0]
                target_r = tr0.get("leg1", {}).get("rno")
                if not ctx.boarding_stop_name and tr0.get("leg1", {}).get("boarding_stop"):
                    ctx.boarding_stop_name = tr0["leg1"]["boarding_stop"].get("name")
                    ctx.boarding_stop_id = tr0["leg1"]["boarding_stop"].get("station_id")
            if not target_r and ctx.last_direct_routes:
                dr0 = ctx.last_direct_routes[0]
                target_r = dr0.get("rno")
                if not ctx.boarding_stop_name and dr0.get("boarding_stop"):
                    ctx.boarding_stop_name = dr0["boarding_stop"].get("name")
                    ctx.boarding_stop_id = dr0["boarding_stop"].get("station_id")

            q_mode = "all"
            u_low = user_text.lower()
            if any(w in u_low for w in ["पहिली", "first", "सकाळची"]):
                q_mode = "first"
            elif any(w in u_low for w in ["शेवटची", "last", "रात्रीची"]):
                q_mode = "last"
            elif any(w in u_low for w in ["पुढची", "next", "पुढील", "अगली"]) or intent == "next_bus":
                q_mode = "next"

            if target_r and target_r in knowledge_service.known_rnos:
                ctx.selected_rno = target_r
                b_name = ctx.boarding_stop_name
                tt_res = timetable_engine.query_route_departures(
                    target_r,
                    boarding_stop_id=ctx.boarding_stop_id,
                    boarding_stop_name=b_name,
                    query_mode=q_mode
                )
                if tt_res.success and tt_res.trips_count > 0:
                    ctx.last_timetable_response = tt_res.model_dump()

                    # Spoken natural text for telephony
                    clean_b_name = re.sub(r'\s*\([UD]\)', '', b_name or '').strip()
                    loc_b_name = stops_registry.get_localized_station_name(ctx.boarding_stop_id, "mr-IN") if ctx.boarding_stop_id else clean_b_name
                    spoken_txt_mr = tt_res.message_mr
                    if loc_b_name and clean_b_name:
                        spoken_txt_mr = spoken_txt_mr.replace(clean_b_name, loc_b_name)
                    spoken_txt_mr = re.sub(r'\s*\([UD]\)', '', spoken_txt_mr)

                    reply = {
                        "mr-IN": tt_res.message_mr,
                        "hi-IN": tt_res.message_hi,
                        "en-IN": tt_res.message_en
                    }.get(lang, tt_res.message_en)
                    return self._response(reply, intent, lang=lang, speech_text=spoken_txt_mr)

            if ctx.origin and ctx.destination:
                tt_res = timetable_engine.get_next_bus_for_od(ctx.origin, ctx.destination)
                if tt_res.success and tt_res.trips_count > 0:
                    ctx.last_timetable_response = tt_res.model_dump()
                    reply = {
                        "mr-IN": tt_res.message_mr,
                        "hi-IN": tt_res.message_hi,
                        "en-IN": tt_res.message_en
                    }.get(lang, tt_res.message_en)
                    return self._response(reply, intent, lang=lang)

            ask_msg = {
                "mr-IN": "तुम्हाला कोणत्या मार्गाची किंवा कुठून कुठे जाणाऱ्या बसची वेळ जाणून घ्यायची आहे? कृपया सांगा.",
                "hi-IN": "आप किस रूट या कहाँ से कहाँ तक की बस का समय जानना चाहते हैं? कृपया बताएं।",
                "en-IN": "Which route or origin-destination would you like the timing for? Please let me know."
            }.get(lang, "Please specify the route or origin and destination.")
            return self._response(ask_msg, intent, lang=lang)

        # -------------------------------------------------------------
        # 10. Fare & Bus Pass Query
        # -------------------------------------------------------------
        if intent in ("fare", "pass_inquiry"):
            t_norm = user_text.lower()

            # Child fare check
            if any(w in t_norm for w in ["मुलगा", "मुलगी", "मुलाचे", "मुलांचे", "लहान मूल", "बालक", "child", "children", "kid", "kids", "बच्चे", "बच्चा"]) or ("वय" in t_norm and re.search(r'\b(?:[१-९]|1[0-2]|[1-9])\b', t_norm)):
                msg = {
                    "mr-IN": "सिटीलिंक नियमांनुसार ५ वर्षांखालील बालकांसाठी प्रवास मोफत आहे. ५ ते १२ वर्षे वयोगटातील बालकांसाठी ५०% (अर्धे तिकीट) दर आकारला जातो. १२ वर्षांवरील प्रवाशांना पूर्ण तिकीट लागू होते.",
                    "hi-IN": "सिटीलिंक नियमानुसार 5 वर्ष से कम उम्र के बच्चों के लिए यात्रा मुफ्त है। 5 से 12 वर्ष के बच्चों के लिए 50% (आधा टिकट) किराया लगता है। 12 वर्ष से अधिक उम्र के लिए पूरा टिकट लागू होता है।",
                    "en-IN": "Under CityLinc rules, travel is free for children under 5 years. Children aged 5 to 12 receive a 50% concession (half ticket). Full adult fare applies above age 12."
                }.get(lang, "Children under 5 travel free; 5 to 12 pay 50% fare.")
                return self._response(msg, "fare", lang=lang)

            # Pass application & issuance / counter location check (Where & How to buy/get pass)
            pass_app_terms = [
                "अप्लाय", "कसं काढायचं", "कसा काढायचा", "कशी काढायची", "कसे काढायचे", "कसं अप्लाय", "कसे अप्लाय",
                "कुठून काढू", "कुठून काढायचा", "कुठून काढायची", "कुठून काढायचे", "कुठून मिळेल", "कुठून मिळतो",
                "कुठे मिळेल", "कुठे मिळतो", "कुठे काढायचा", "कुठे काढू", "कसा काढू", "कशी काढू",
                "कुठून", "कुठे", "काढू", "मिळेल", "मिळतो", "केंद्रावर", "काउंटर",
                "कहाँ बनता", "कैसे बनवाएं", "कैसे बनाएं", "कहाँ से मिलेगा", "कहाँ मिलेगा", "किधर मिलेगा", "कहाँ से लूँ",
                "apply", "how to apply", "application", "where to get", "where to buy", "from where", "where can i get"
            ]
            is_application_query = any(w in t_norm for w in pass_app_terms)

            # Check if this inquiry is specifically regarding the 1-Day Open Pass
            is_one_day_context = any(w in t_norm for w in ["१", "1", "एक", "एका", "दैनिक", "daily", "ओपन", "open"]) or (
                ctx.last_response_text and any(w in ctx.last_response_text for w in ["१ दिवस", "1 दिवस", "ओपन पास", "₹११०", "110"])
            )
            if is_application_query:
                if is_one_day_context:
                    msg = {
                        "mr-IN": "१ दिवसाचा ओपन पास (₹११०) तुम्ही थेट चालत्या बसमध्ये वाहकाकडून (Conductor) किंवा सीबीएस आणि निमाणी बस स्थानक काउंटरवरून रोख किंवा UPI ने त्वरित काढू शकता. यासाठी कोणत्याही कागदपत्रांची गरज नसते.",
                        "hi-IN": "1 दिन का ओपन पास (₹110) आप सीधे चलती बस में कंडक्टर से या सीबीएस और निमाणी बस स्टैंड काउंटर से नकद या UPI द्वारा तुरंत ले सकते हैं। इसके लिए किसी दस्तावेज़ की आवश्यकता नहीं है।",
                        "en-IN": "You can purchase the 1-Day Open Pass (₹110) directly on board from the bus conductor or from CBS and Nimani bus station counters via cash or UPI. No documents required."
                    }.get(lang, "1-Day pass (₹110) can be purchased directly from the bus conductor or CBS/Nimani counters.")
                    return self._response(msg, "fare", lang=lang)
                else:
                    msg = {
                        "mr-IN": "सिटीलिंक बस पास (मासिक व विद्यार्थी) काढण्यासाठी तुम्ही सीबीएस (CBS), निमाणी (Nimani), किंवा नाशिक रोड (Nashik Road) येथील अधिकृत पास केंद्रावर जाऊन अर्ज करू शकता. विद्यार्थी सवलतीसाठी शाळा किंवा कॉलेजचे बोनाफाईड किंवा ओळखपत्र आवश्यक आहे, तर १ दिवसाचा पास थेट बस वाहकाकडूनही मिळतो.",
                        "hi-IN": "सिटीलिंक बस पास (मासिक और छात्र) बनवाने के लिए आप सीबीएस (CBS), निमाणी (Nimani), या नाशिक रोड (Nashik Road) बस स्थानक के अधिकृत पास केंद्र पर जा सकते हैं। छात्र छूट के लिए बोनाफाइड या आईडी कार्ड आवश्यक है, और 1 दिन का पास सीधे बस कंडक्टर से भी मिल जाता है।",
                        "en-IN": "To apply for a CityLinc bus pass (monthly or student), please visit the authorized pass counters at CBS, Nimani, or Nashik Road bus stations. Student concession requires a school/college Bonafide Certificate or ID, while 1-Day pass is also available directly from conductors."
                    }.get(lang, "Visit CBS, Nimani, or Nashik Road pass centers to apply.")
                    return self._response(msg, "fare", lang=lang)

            # Student concession check
            if any(w in t_norm for w in ["student", "विद्यार्थी", "विद्यार्थ्यांसाठी", "स्टुडंट", "छात्र", "सवलत", "सवलती"]):
                msg = {
                    "mr-IN": "सिटीलिंक विद्यार्थी पास (Student Pass): ३० दिवसांच्या मासिक पासवर ५०% सवलत आहे, आणि ९० दिवसांच्या त्रैमासिक पासवर ६६.६०% सवलत मिळते. हा पास नाशिक शहरातील सर्व सामान्य बस प्रवासासाठी वैध आहे.",
                    "hi-IN": "सिटीलिंक छात्र पास (Student Pass): 30 दिनों के पास पर 50% छूट और 90 दिनों के पास पर 66.60% छूट मिलती है। यह नाशिक शहर की सभी बसों में मान्य है।",
                    "en-IN": "CityLinc Student Bus Pass: 50% concession on 30-Day monthly pass and 66.60% concession on 90-Day quarterly pass across all Nashik routes."
                }.get(lang, "Student pass offers 50% discount for 30 days and 66.6% discount for 90 days.")
                return self._response(msg, "fare", lang=lang)

            # Granular bus pass queries (1-Day, 7-Day, 30-Day, 90-Day, 180-Day) vs Full Catalog
            if self.is_genuine_bus_pass_query(user_text):
                # 1. 1-Day / Daily / Open Pass
                if any(re.search(p, t_norm, re.IGNORECASE) for p in [
                    r'(?:१|एक|एका|1)\s*(?:दिवसाचा|दिवसांचा|दिवसात|दिवसासाठी|दिवस|दिन|day|days)?\s*(?:ओपन|डे|open|daily)?\s*पास',
                    r'ओपन\s*(?:एंडेड\s*)?पास',
                    r'open\s*(?:ended\s*)?pass',
                    r'daily\s*pass',
                    r'डेली\s*पास',
                    r'(?:एक|एका)\s*दिवसाचा',
                    r'(?:एक|एका)\s*दिवसात'
                ]):
                    msg = {
                        "mr-IN": "सिटीलिंक १ दिवसाचा अमर्यादित ओपन पास ₹११० आहे. हा पास दिवसभरात सर्व सिटीलिंक बसेसमध्ये अमर्यादित प्रवासासाठी वापरता येतो.",
                        "hi-IN": "सिटीलिंक 1 दिन का अनलिमिटेड ओपन पास ₹110 का है। इससे आप दिन भर किसी भी सिटीलिंक बस में असीमित यात्रा कर सकते हैं।",
                        "en-IN": "CityLinc 1-Day Unlimited Open Pass is ₹110, valid for unlimited travel on all CityLinc bus routes for the entire day."
                    }.get(lang, "CityLinc 1-Day Open Pass is ₹110.")
                    return self._response(msg, "fare", lang=lang)

                # 2. 7-Day / Weekly Pass (with negative lookbehind so 'दिवसात' does not trigger 'सात')
                if any(re.search(p, t_norm, re.IGNORECASE) for p in [
                    r'(?<![\u0900-\u097Fa-zA-Z0-9])(?:७|सात|7)\s*(?:दिवसाचा|दिवसांचा|दिन|day|days)?\s*पास',
                    r'साप्ताहिक\s*पास',
                    r'weekly\s*pass'
                ]):
                    msg = {
                        "mr-IN": "सिटीलिंक ७ दिवसांचा साप्ताहिक पास ₹५३० आहे.",
                        "hi-IN": "सिटीलिंक 7 दिनों का साप्ताहिक पास ₹530 का है।",
                        "en-IN": "CityLinc 7-Day weekly pass is ₹530."
                    }.get(lang, "CityLinc 7-Day weekly pass is ₹530.")
                    return self._response(msg, "fare", lang=lang)

                # 3. Monthly / 30-Day Pass
                if any(re.search(p, t_norm, re.IGNORECASE) for p in [
                    r'(?<![\u0900-\u097Fa-zA-Z0-9])(?:३०|30)\s*(?:दिवसाचा|दिवसांचा|दिन|day|days)?\s*पास',
                    r'मासिक\s*पास',
                    r'महिन्याचा\s*पास',
                    r'monthly\s*pass'
                ]):
                    msg = {
                        "mr-IN": "सिटीलिंक ३० दिवसांचा मासिक पास सर्वसामान्य प्रवाशांसाठी ₹२,१०० आहे. विद्यार्थ्यांना यावर ५०% सवलत मिळून तो ₹१,०५० मध्ये मिळतो.",
                        "hi-IN": "सिटीलिंक 30 दिनों का मासिक पास सामान्य नागरिकों के लिए ₹2,100 का है। छात्रों को 50% छूट के साथ यह ₹1,050 में मिलता है।",
                        "en-IN": "CityLinc 30-Day monthly pass is ₹2,100 for general passengers and ₹1,050 for students (50% concession)."
                    }.get(lang, "CityLinc 30-Day monthly pass is ₹2,100.")
                    return self._response(msg, "fare", lang=lang)

                # 4. Quarterly / 90-Day Pass
                if any(re.search(p, t_norm, re.IGNORECASE) for p in [
                    r'(?<![\u0900-\u097Fa-zA-Z0-9])(?:९०|90)\s*दिवसा',
                    r'त्रैमासिक\s*पास',
                    r'quarterly\s*pass',
                    r'तीन\s*महिन्या'
                ]):
                    msg = {
                        "mr-IN": "सिटीलिंक ९० दिवसांचा त्रैमासिक पास ₹५,२५० आहे. विद्यार्थ्यांना यावर ६६.६% सवलत मिळते.",
                        "hi-IN": "सिटीलिंक 90 दिनों का त्रैमासिक पास ₹5,250 का है। छात्रों को 66.6% छूट मिलती है।",
                        "en-IN": "CityLinc 90-Day quarterly pass is ₹5,250 with student concessions available."
                    }.get(lang, "CityLinc 90-Day quarterly pass is ₹5,250.")
                    return self._response(msg, "fare", lang=lang)

                # 5. Semi-Annual / 180-Day Pass
                if any(re.search(p, t_norm, re.IGNORECASE) for p in [
                    r'(?<![\u0900-\u097Fa-zA-Z0-9])(?:१८०|180)\s*दिवसा',
                    r'अर्धवार्षिक\s*पास',
                    r'सहा\s*महिन्या',
                    r'half\s*yearly'
                ]):
                    msg = {
                        "mr-IN": "सिटीलिंक १८० दिवसांचा अर्धवार्षिक पास ₹९,४५० आहे.",
                        "hi-IN": "सिटीलिंक 180 दिनों का अर्धवार्षिक पास ₹9,450 का है।",
                        "en-IN": "CityLinc 180-Day semi-annual pass is ₹9,450."
                    }.get(lang, "CityLinc 180-Day semi-annual pass is ₹9,450.")
                    return self._response(msg, "fare", lang=lang)

                # Fallback to full catalog only when general pass info requested
                msg = {
                    "mr-IN": "सिटीलिंक बस पास दर: १ दिवसाचा ओपन पास ₹११०, ७ दिवस ₹५३०, ३० दिवसांचा मासिक पास ₹२,१००, त्रैमासिक पास (९० दिवस) ₹५,२५०, आणि अर्धवार्षिक पास (१८० दिवस) ₹९,४५०. विद्यार्थ्यांना मासिक पासवर ५०% सवलत मिळते.",
                    "hi-IN": "सिटीलिंक बस पास दर: 1 दिन का पास ₹110, 7 दिन ₹530, 30 दिन का अनलिमिटेड मासिक पास ₹2,100, 90 दिन ₹5,250, और 180 दिन ₹9,450 है। छात्रों को 50% छूट मिलती है।",
                    "en-IN": "CityLinc All-Route Bus Passes: 1-Day Open Pass is ₹110, 7-Day is ₹530, 30-Day monthly pass is ₹2,100, 90-Day is ₹5,250, and 180-Day is ₹9,450. Students receive 50% concession."
                }.get(lang, "CityLinc 30-Day pass is ₹2,100; 90-Day pass is ₹5,250.")
                return self._response(msg, "fare", lang=lang)

            # Origin-Destination specific fare check (e.g. "Kiraya kitna lagega CBS se Dwarka ka?")
            fare_od = self._extract_origin_destination(user_text)
            if fare_od:
                f_orig, f_dest = fare_od
                s_res = route_engine.search_routes(f_orig, f_dest)
                if s_res.success and s_res.fare_estimate:
                    fare = s_res.fare_estimate.get("single_fare_inr", 20)
                    dist = s_res.fare_estimate.get("distance_km", 10.0)
                    o_disp = s_res.origin.display_name
                    d_disp = s_res.destination.display_name
                    o_disp_mr = s_res.origin.display_name_mr.split("(")[0].replace("/", "").strip() if hasattr(s_res.origin, "display_name_mr") and s_res.origin.display_name_mr else o_disp
                    d_disp_mr = s_res.destination.display_name_mr.split("(")[0].replace("/", "").strip() if hasattr(s_res.destination, "display_name_mr") and s_res.destination.display_name_mr else d_disp
                    fare_bd = s_res.fare_estimate.get("fare_breakdown")
                    fare_detail_mr = fare_service.format_fare_message(fare_bd, lang="mr-IN") if fare_bd else f"एका व्यक्तीचे तिकीट भाडे ₹{fare} आहे"
                    fare_detail_hi = fare_service.format_fare_message(fare_bd, lang="hi-IN") if fare_bd else f"एक व्यक्ति का टिकट किराया ₹{fare} है"
                    fare_detail_en = fare_service.format_fare_message(fare_bd, lang="en-IN") if fare_bd else f"single adult ticket fare is ₹{fare}"

                    msg = {
                        "mr-IN": f"{o_disp_mr} ते {d_disp_mr} ({dist} किमी) प्रवासासाठी {fare_detail_mr}. (मासिक पासवर ५०% सवलत उपलब्ध).",
                        "hi-IN": f"{o_disp_mr} से {d_disp_mr} ({dist} किमी) की यात्रा के लिए {fare_detail_hi}। (मासिक पास पर 50% छूट उपलब्ध है)।",
                        "en-IN": f"For travel between {o_disp} and {d_disp} ({dist} km), {fare_detail_en}. (Monthly pass discount available)."
                    }.get(lang, f"The fare is ₹{fare}.")
                    return self._response(msg, "fare", lang=lang)

            orig = ctx.origin_display or ctx.origin
            dest = ctx.destination_display or ctx.destination
            if orig and dest:
                if not ctx.last_fare_estimate or not ctx.last_fare_estimate.get("single_fare_inr"):
                    try:
                        s_res = route_engine.search_routes(orig, dest)
                        if s_res and s_res.fare_estimate:
                            ctx.last_fare_estimate = s_res.fare_estimate
                    except Exception:
                        pass

                fare = ctx.last_fare_estimate.get("single_fare_inr", 20) if ctx.last_fare_estimate else 20
                dist = ctx.last_fare_estimate.get("distance_km", 10.0) if ctx.last_fare_estimate else 10.0
                fare_bd = ctx.last_fare_estimate.get("fare_breakdown") if ctx.last_fare_estimate else None
                fare_detail_mr = fare_service.format_fare_message(fare_bd, lang="mr-IN") if fare_bd else f"एका व्यक्तीचे तिकीट भाडे ₹{fare} आहे"
                fare_detail_hi = fare_service.format_fare_message(fare_bd, lang="hi-IN") if fare_bd else f"एक व्यक्ति का टिकट किराया ₹{fare} है"
                fare_detail_en = fare_service.format_fare_message(fare_bd, lang="en-IN") if fare_bd else f"single adult ticket fare is ₹{fare}"

                def _spoken_clean_name(name_val: Optional[str]) -> str:
                    if not name_val:
                        return ""
                    try:
                        res = route_engine.resolve_place(name_val)
                        if res and res.display_name_mr:
                            return res.display_name_mr.split("(")[0].replace("/", "").strip()
                    except Exception:
                        pass
                    return name_val.split("(")[0].replace("/", "").strip()

                orig_mr = _spoken_clean_name(orig)
                dest_mr = _spoken_clean_name(dest)

                msg = {
                    "mr-IN": f"{orig_mr} ते {dest_mr} ({dist} किमी) प्रवासासाठी {fare_detail_mr}. (मासिक पासवर ५०% सवलत उपलब्ध).",
                    "hi-IN": f"{orig_mr} से {dest_mr} ({dist} किमी) की यात्रा के लिए {fare_detail_hi}। (मासिक पास पर 50% छूट उपलब्ध है)।",
                    "en-IN": f"For travel between {orig} and {dest} ({dist} km), {fare_detail_en}. (Monthly pass discount available)."
                }.get(lang, f"The fare is ₹{fare}.")

                spoken_fare = {
                    "mr-IN": f"{orig_mr} ते {dest_mr} प्रवासासाठी {fare_detail_mr}.",
                    "hi-IN": f"{orig_mr} से {dest_mr} यात्रा के लिए {fare_detail_hi}।",
                    "en-IN": f"Travel between {orig} and {dest} costs {fare_detail_en}."
                }.get(lang, msg)

                return self._response(msg, "fare", speech_text=spoken_fare, lang=lang)

            # If user asks fare for recently suggested journey or active fare estimate exists
            if ctx.last_fare_estimate:
                fare = ctx.last_fare_estimate.get("single_fare_inr", 20)
                dist = ctx.last_fare_estimate.get("distance_km", 10.0)
                fare_bd = ctx.last_fare_estimate.get("fare_breakdown")
                fare_detail_mr = fare_service.format_fare_message(fare_bd, lang="mr-IN") if fare_bd else f"एका व्यक्तीचे तिकीट भाडे ₹{fare} आहे"
                fare_detail_hi = fare_service.format_fare_message(fare_bd, lang="hi-IN") if fare_bd else f"एक व्यक्ति का टिकट किराया ₹{fare} है"
                fare_detail_en = fare_service.format_fare_message(fare_bd, lang="en-IN") if fare_bd else f"single adult ticket fare is ₹{fare}"

                msg = {
                    "mr-IN": f"या प्रवासासाठी ({dist} किमी) {fare_detail_mr}. (मासिक पासवर ५०% सवलत उपलब्ध).",
                    "hi-IN": f"इस यात्रा के लिए ({dist} किमी) {fare_detail_hi}। (मासिक पास पर 50% छूट उपलब्ध है)।",
                    "en-IN": f"For this trip ({dist} km), {fare_detail_en}. (Monthly pass discount available)."
                }.get(lang, f"The fare is ₹{fare}.")

                spoken_fare = {
                    "mr-IN": f"या प्रवासासाठी {fare_detail_mr}.",
                    "hi-IN": f"इस यात्रा के लिए {fare_detail_hi}।",
                    "en-IN": f"For this trip, {fare_detail_en}."
                }.get(lang, msg)

                return self._response(msg, "fare", speech_text=spoken_fare, lang=lang)

            msg = {
                "mr-IN": "सिटीलिंक नाशिक बस तिकीट दर १ जानेवारी २०२३ च्या अधिकृत टप्प्यांनुसार अंतरावर आधारित आहेत. १ दिवसाचा ओपन पास ₹११० आणि ३० दिवसांचा मासिक पास ₹२,१०० आहे.",
                "hi-IN": "सिटीलिंक बस टिकट का किराया १ जनवरी २०२३ की आधिकारिक तालिका के अनुसार दूरी पर आधारित है। 1 दिन का ओपन पास ₹110 और 30 दिन का पास ₹2,100 है।",
                "en-IN": "CityLinc bus fares are distance-based according to official Jan-2023 tariff slabs. 1-Day open pass is ₹110 and 30-Day pass is ₹2,100."
            }.get(lang, "Bus fares are distance-based. 1-Day pass is ₹110 and 30-Day pass is ₹2,100.")
            return self._response(msg, "fare", lang=lang)

        # General inquiry about CityLinc bus service
        if any(w in user_text.lower() for w in ["सिटीलिंकबद्दल", "सिटीलिंकची माहिती", "citylinc", "सिटीलिंक", "bus information", "बस सेवेबद्दल"]):
            gen_info_msg = {
                "mr-IN": "मी CityLinc नाशिक बस सेवेचा सहाय्यक आहे. मी आपल्याला बसचे मार्ग, वेळापत्रक, तिकीट दर आणि बस पासबद्दल माहिती देऊ शकतो. आपल्याला नेमकी कोणती माहिती हवी आहे?",
                "hi-IN": "मैं CityLinc नाशिक बस सेवा का सहायक हूँ। मैं आपको बस रूट, समय-सारणी, टिकट किराया और बस पास की जानकारी दे सकता हूँ। आपको किस जानकारी की आवश्यकता है?",
                "en-IN": "I am CityLinc Nashik bus assistant. I can help you with bus routes, timetables, fares, and bus passes. What information do you need?"
            }.get(lang, "I can assist you with CityLinc routes, schedules, fares, and passes. How may I help?")
            return self._response(gen_info_msg, "general", lang=lang, handled_deterministically=True)

        # Fallback for unrecognized general queries - NEVER return empty string
        fallback_msg = {
            "mr-IN": "मला समजले नाही. कृपया तुम्हाला कुठून कुठे जायचे आहे ते सांगा (उदा. 'निमाणी ते सीबीएस' किंवा 'नाशिक रोडला जायचं आहे').",
            "hi-IN": "मुझे समझ नहीं आया। कृपया बताएं कि आपको कहाँ से कहाँ जाना है (जैसे 'निमाणी से सीबीएस' या 'नाशिक रोड जाना है')।",
            "en-IN": "I didn't quite catch that. Please let me know your origin and destination (e.g., 'From Nimani to CBS' or 'I want to go to Nashik Road')."
        }.get(lang, "Please specify your origin and destination.")
        return self._response(fallback_msg, "general", lang=lang, handled_deterministically=False)

    def _extract_route_number(self, text: str) -> Optional[str]:
        """Extracts route number candidate from query text."""
        norm = text
        for d_char, a_digit in DEVANAGARI_DIGITS.items():
            norm = norm.replace(d_char, a_digit)
        m = re.search(r'(?:मार्ग|रूट|रुट|route|bus\s*no\.?|बस\s*नं\.?|नंबर)\s*([0-9]{1,4}[a-zA-Z]?)', norm, re.IGNORECASE)
        if not m:
            m = re.search(r'(?:^|\s)([0-9]{1,4}[a-zA-Z]?)\s*(?:ची\s+बस|ची|नंबर|नंबरची|number)', norm, re.IGNORECASE)
        if not m:
            m = re.match(r'^\s*(?:bus\s*)?([0-9]{1,4}[a-zA-Z]?)\s*[\.\!।,]*\s*$', norm, re.IGNORECASE)
        if m:
            cand = m.group(1).upper()
            if cand in knowledge_service.known_rnos or cand.isdigit():
                return cand
        return None

    def _clean_token(self, t: str) -> str:
        val = t.strip()

        # Strip common vocative particles / discourse tags (e.g., 'रे बाबा', 'दादा', 'भावा')
        vocatives_patterns = [
            r'(?<![\u0900-\u097F])(?:रे\s*बाबा|बाबा|दादा|भावा|भाऊ|मित्रा|यार|भाई|सर|मॅडम)(?![\u0900-\u097F])',
            r'\b(?:sir|madam|bro|dude)\b'
        ]
        for voc in vocatives_patterns:
            val = re.sub(voc, ' ', val, flags=re.IGNORECASE)

        # Strip leading time prefixes
        val = re.sub(r'^(?:सकाळी|दुपारी|संध्याकाळी|रात्री)?\s*(?:[0-9]{1,2}|[०-९]{1,2})\s*(?:वाजता|बजे|am|pm)?\s*', '', val, flags=re.IGNORECASE)

        prefixes = [
            "हॅलो,", "हॅलो", "नमस्कार,", "नमस्कार", "नमस्ते,", "नमस्ते", "hello,", "hello",
            "अरे यार, ", "अरे यार ", "अरे, ", "अहो दादा, ", "अहो दादा ", "भावा, ", "भावा ", "भाऊ, ", "भाऊ ", "दादा, ", "दादा ", "मित्रा, ", "मित्रा ", "यार, ", "यार ",
            "bhaiya, ", "bhaiya ", "bhai, ", "bhai ", "kiraya kitna lagega ", "kiraya ",
            "मला ना जरा ", "मला जरा ", "मला ना ", "ना जरा ", "जरा ",
            "मला फक्त ", "मला कृपया ", "मला आता ", "मला तर ", "मला सांगा ना ", "मला सांगा ", "मला ",
            "डायरेक्ट ", "येथे ", "इथे ", "तिथे ", "तिकडे ", "प्रत्येक ", "direct ",
            "आम्हाला ", "कृपया मला ", "कृपया ", "ना ", "हो ", "फक्त ",
            "मुझे ", "कृपया मुझे ", "please ", "can you tell me ", "i want to go from ", "how to go from ",
            "how can i reach ", "how to get to ", "how do i go to ", "i want to travel from ",
            "i want to go to ", "how to reach ", "from ", "आता ", "ते ", "ते आपलं ", "आपलं ", "आपल्या ", "आपला "
        ]
        suffixes = [
            " बस स्टॉप", " बस स्थानक", " बस स्टँड", " थांबा", " स्टॉप", " बस", " गाडी", " bus", " stop",
            " ला कसं जायचं", " ला कसे जायचे", " ला कसं", " ला कसे", " कसं जायचं", " कसे जायचे", " कसं", " कसे", " कशी जायची",
            " कधी हाय", " कधी आहे", " भेटेल का", " मिळेल का", " उपलब्ध आहे का", " जाते का",
            " जाणाऱ्या बसमध्ये", " जाणाऱ्या बस", " जाणाऱ्या गाडीत", " जाणाऱ्या गाडी", " जाणाऱ्या गाड्या", " जाणाऱ्या",
            " जाने वाली बस", " जाने वाली", " बसमध्ये", " गाडीत", " गाडीमध्ये",
            " जाणारी पुढची गाडी", " जाणारी गाडी", " जाणारी", " पुढची गाडी", " गाडी कधी", " बस कधी",
            " जायचं आहे", " जायचे आहे", " जायचंय", " जायचेय", " जायचं", " जायचे", " जाणे आहे", " जाना है", " जाना",
            " जाण्यासाठी कोणती बस उपलब्ध आहे", " जाण्यासाठी कोणती बस आहे", " जाण्यासाठी कोणती गाडी उपलब्ध आहे",
            " जाण्यासाठी कोणती बस जाते", " जाण्यासाठी बस", " जाण्यासाठी",
            " कोणती बस जाते", " कोणती बस उपलब्ध आहे", " कोणती गाडी जाते", " कोणती बस", " कोणती गाडी",
            " उपलब्ध आहे", " उपलब्ध आहेत", " जाते", " जातात", " पर्यंत", " ला", " कडे",
            " to go", " want to reach",
            " ke liye next bus kab hai", " ke liye bus kab hai", " ke liye bus", " ke liye",
            " direct bus available hai kya", " bus available hai kya", " available hai kya", " direct bus",
            " kab hai", " kitna lagega", " lagega", " ka"
        ]

        changed = True
        while changed:
            changed = False
            val = val.strip(' ,.?!;:()\"\'’‘[]{}')
            for pfx in prefixes:
                if val.lower().startswith(pfx.lower()):
                    val = val[len(pfx):].strip()
                    changed = True
                    break
            for sfx in suffixes:
                if val.lower().endswith(sfx.lower()):
                    val = val[:-len(sfx)].strip()
                    changed = True
                    break

        # Marathi oblique case normalization (विभक्ती सामान्य रूप -> प्रथमा)
        obliques = [
            ("नाक्या", "नाका"),
            ("फाट्या", "फाटा"),
            ("चौका", "चौक"),
            ("मंदिरा", "मंदिर"),
            ("स्थानका", "स्थानक"),
            ("सर्कलला", "सर्कल"),
            ("रोडला", "रोड"),
        ]
        for obl, nom in obliques:
            if val.endswith(obl):
                val = val[:-len(obl)] + nom
                break

        return val.strip(' ,.?!;:()\"\'’‘[]{}')

    def _extract_confirmation_stop(self, text: str) -> Optional[str]:
        """Extracts the queried waypoint or stop from a route confirmation question."""
        norm = text.strip()

        # English: Does this bus / will this bus go through / stop at / serve [Stop]?
        m_en = re.search(r'(?:does\s+(?:this|the)\s+bus|will\s+this\s+bus|is\s+this\s+bus)\s+(?:also\s+)?(?:go\s+through|pass\s+through|stop\s+at|serve|go\s+to|reach|cover)\s+([a-zA-Z0-9\s]+?)(?:\s*(?:also|too|\?|$))', norm, re.IGNORECASE)
        if m_en:
            return self._clean_token(m_en.group(1))

        # Marathi: ही बस / ही गाडी [Stop] वरून / कडे / ला / मधून / तिथून [पण] जाते का / जाते ना / थांबते का / थांबते ना
        m_mr = re.search(r'(?:ही\s+बस|ही\s+गाडी|हा\s+मार्ग|या\s+बसने|बस)\s+([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:वरून|पा(?:सू|सु)न|हून|मधून|ला|कडे|तिथून)?\s*(?:पण\s+)?(?:जाते\s+का|जाते\s+ना|जाईल\s+का|थांबते\s+का|थांबते\s+ना|येते\s+का|जाणार\s+का|होते\s+का|\?|$)', norm, re.IGNORECASE)
        if m_mr:
            token = self._clean_token(m_mr.group(1))
            for sfx in ["वरून", "पासून", "हून", "मधून", "ला", "कडे"]:
                if token.endswith(sfx):
                    token = token[:-len(sfx)].strip()
            if token and token not in ["पण", "का", "ना", "बस"]:
                return token

        # Marathi alternative: [Stop] वरून पण जाते ना? / [Stop] वरून जाते का?
        m_mr_alt = re.search(r'([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:वरून|पा(?:सू|सु)न|हून|मधून)\s*(?:पण\s+)?(?:जाते\s+का|जाते\s+ना|जाईल\s+का|थांबते\s+का|थांबते\s+ना|\?)', norm, re.IGNORECASE)
        if m_mr_alt:
            token = self._clean_token(m_mr_alt.group(1))
            for pfx in ["ही बस", "ही गाडी", "हा मार्ग", "या बसने"]:
                if token.lower().startswith(pfx):
                    token = token[len(pfx):].strip()
            if token and token not in ["पण", "का", "ना"]:
                return token

        # Hindi: क्या यह बस / ये बस [Stop] से / पर (भी) जाती है क्या / रुकती है क्या / जाती है ना
        m_hi = re.search(r'(?:क्या\s+यह\s+बस|क्या\s+ये\s+बस|ये\s+बस|यह\s+बस)\s+([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:से|पर|तक)?\s*(?:भी\s+)?(?:होकर\s+)?(?:जाती\s+है\s+क्या|जाती\s+है\s+ना|रुकती\s+है\s+क्या|रुकती\s+है\s+ना|जाएगी\s+क्या|\?|$)', norm, re.IGNORECASE)
        if m_hi:
            token = self._clean_token(m_hi.group(1))
            for sfx in ["से", "पर", "तक"]:
                if token.endswith(sfx):
                    token = token[:-len(sfx)].strip()
            if token and token not in ["भी", "क्या", "ना"]:
                return token

        # Roman Marathi / Hinglish: ye bus [Stop] se jaati hai na? / hi bus [Stop] varun jaate ka?
        m_rom = re.search(r'(?:ye\s+bus|yeh\s+bus|hi\s+bus)\s+([a-zA-Z0-9\s]+?)\s*(?:se|varun|houn|la)?\s*(?:pan\s+)?(?:jaati\s+hai|jaate\s+ka|jaate\s+na|jaayegi\s+kya|rukegi\s+kya)', norm, re.IGNORECASE)
        if m_rom:
            return self._clean_token(m_rom.group(1))

        return None

    def _extract_negation_correction(
        self,
        text: str,
        ctx: SessionTransitContext
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        Detects negation corrections such as:
        - 'नाही, सीबीएस नाही, शालिमारला जायचं आहे'
        - 'सीबीएस नाही, शालिमार'
        - 'निमाणी नहीं, सीबीएस जाना है'
        - 'no, not CBS, Shalimar'
        - 'नाही, मला सातपूरवरून जायचं आहे'
        - 'ना निमानी नाही रे बाबा, निमानी फक्त निमानी'
        Returns (action_type, old_entity, new_entity) where action_type is 'dest', 'origin', or None.
        """
        t = text.strip()

        # Clean vocatives first so idiom tokens (e.g., 'रे बाबा', 'दादा') are not misidentified as places
        vocatives_patterns = [
            r'\bरे\s*बाबा\b', r'\bबाबा\b', r'\bदादा\b', r'\bभावा\b', r'\bभाऊ\b',
            r'\bमित्रा\b', r'\bयार\b', r'\bभाई\b'
        ]
        t_voc = t
        for voc in vocatives_patterns:
            t_voc = re.sub(voc, ' ', t_voc, flags=re.IGNORECASE)
        t_voc = re.sub(r'\s+', ' ', t_voc).strip()

        m_lead = re.match(r'^(?:नाही|नको|नहीं|no)[,\s]+', t_voc, re.IGNORECASE)
        t_clean = t_voc[m_lead.end():].strip() if m_lead else t_voc

        # Pattern 1: [Old] नाही/नहीं/not, [New]
        m_corr = re.search(
            r'([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:नाही|नको|नहीं|not)[,\s]+(?:मला\s+|मुझे\s+)?([a-zA-Z0-9\u0900-\u097F\s]+)',
            t_voc,
            re.IGNORECASE
        )
        if m_corr:
            old_p = self._clean_token(m_corr.group(1))
            new_p = m_corr.group(2).strip()
            old_p = re.sub(r'^(?:नाही|नको|नहीं|no)[,\s]+', '', old_p, flags=re.IGNORECASE).strip()

            # Clean trailing verbs from new_p
            new_p_clean = re.sub(
                r'\s*(?:जायचे|जायचं|जायचेय|जायचंय|जाना\s*है|जाना|पोहोचायचे|to\s*go|निघायचे|आहे|का|\?|\.|$).*',
                '',
                new_p,
                flags=re.IGNORECASE
            ).strip()
            new_p_clean = self._clean_token(new_p_clean)

            # Ensure new_p_clean actually resolves to a valid transit place/stop
            new_res = route_engine.resolve_place(new_p_clean)
            if not new_res.matched_station_ids:
                # Try individual words if user said e.g. "निमानी फक्त निमानी"
                found_tok = None
                for word in new_p_clean.split():
                    w_c = self._clean_token(word)
                    if route_engine.resolve_place(w_c).matched_station_ids:
                        found_tok = w_c
                        break
                if found_tok:
                    new_p_clean = found_tok
                    new_res = route_engine.resolve_place(new_p_clean)
                else:
                    return None, None, None

            # Check if old_p matches current destination or if new_p has destination markers
            dest_res = route_engine.resolve_place(old_p)
            ctx_dest_res = route_engine.resolve_place(ctx.destination or "")
            if (
                ctx.destination
                and (old_p.lower() in ctx.destination.lower() or dest_res.canonical_name == ctx_dest_res.canonical_name)
            ) or any(sfx in new_p for sfx in ["ला", "कडे", "पर्यंत", "स", "तक", "को", "to"]):
                return "dest", old_p, new_p_clean

            # Check if old_p matches current origin or if new_p has origin markers
            orig_res = route_engine.resolve_place(old_p)
            ctx_orig_res = route_engine.resolve_place(ctx.origin or "")
            if (
                ctx.origin
                and (old_p.lower() in ctx.origin.lower() or orig_res.canonical_name == ctx_orig_res.canonical_name)
            ) or any(sfx in new_p for sfx in ["वरून", "पासून", "हून", "कडून", "से", "from"]):
                return "origin", old_p, new_p_clean

            # Default: treat as destination correction if destination exists
            if ctx.destination:
                return "dest", old_p, new_p_clean
            return "origin", old_p, new_p_clean

        # Pattern 2 & 3: Single origin or dest update with explicit leading negation (e.g. 'नाही, मला सातपूरवरून जायचं आहे')
        if m_lead:
            orig_cand = self._extract_single_origin(t_clean)
            if orig_cand:
                return "origin", None, orig_cand

            dest_cand = self._extract_single_destination(t_clean)
            if dest_cand:
                return "dest", None, dest_cand

        return None, None, None

    def _extract_single_destination(self, text: str) -> Optional[str]:
        """Extracts single destination place token when user specifies destination without origin."""
        norm = text.strip().rstrip(".?!।\u0964 ")
        invalid_dest_words = {
            "म", "मला", "आम्हाला", "मी", "आम्ही", "आपण", "जा", "ये", "जाणे", "येणे", "बस", "गाडी", "मुझे", "हमको",
            "तुला", "त्याला", "तिला", "तुम्हाला", "आपल्याला", "कोणाला", "कशाला", "त्याबद्दल", "याबद्दल"
        }

        # If query is about passes, tickets, fares, or timetables, do NOT hijack as a destination search
        if any(w in norm.lower() for w in ["पास", "pass", "तिकीट", "तिकिट", "ticket", "किराया", "भाडे", "भाडं", "वेळापत्रक", "timetable", "schedule"]):
            return None

        # Exclude conversational inquiry / complaints / past questions from destination extraction
        conversational_question_markers = {
            "विचारली", "विचारले", "विचारला", "विचारलं", "विचारतोय", "विचारतेय", "सांगितलं", "सांगितली", "सांगितले",
            "बोललो", "बोलले", "थमन", "थांबतं", "थांबते", "का", "काय", "कशासाठी", "कसं", "कसे", "का बरं"
        }
        tokens_set = set(re.findall(r'[a-zA-Z0-9\u0900-\u097F]+', norm.lower()))
        if any(w in tokens_set for w in conversational_question_markers):
            has_explicit_travel_verb = any(v in norm for v in ["जायचं", "जायचे", "निघायचे", "पोहोचायचे", "जाना है", "पहुंचना है", "go to", "take me to"])
            if not has_explicit_travel_verb:
                return None

        # If contains origin markers (from, वरून, पासून, तून, हून, कडून, \bसे\b, \bse\b), it's not a pure single destination
        if re.search(r'(?:\bfrom\b|पा(?:सू|सु)न|वरून|तून|हून|कडून|\b(?:से|se)\b)', norm, re.IGNORECASE):
            return None

        # Strip trailing filler pronouns (मला, आम्हाला, त्याला, तुला, etc.) so 'तुला' is not chopped into 'तु' + 'ला'
        norm_mr = re.sub(r'\s*(?:मला|आम्हाला|त्याला|तिला|तुम्हाला|तुला|आपल्याला|मलाच|आम्हालाच)\s*$', '', norm, flags=re.IGNORECASE).strip()

        # Marathi patterns:
        pronoun_stems = {"तु", "म", "त्या", "ति", "आम्हा", "तुम्हा", "आपल्या", "कोणा", "कशा"}
        invalid_dest_words.update(pronoun_stems)

        m_mr = re.search(
            r'(?:आता\s+)?(?:मला\s+)?(?:ना\s+)?(?:जरा\s+)?([a-zA-Z0-9\u0900-\u097F\s]+?)(?:ला|कडे|पर्यंत)\s*(?:जायचे|जायचं|जायचेय|जायचंय|पोहोचायचे|पोहोचायचं|निघायचे|निघायचं|कसे\s+जावे|जाता\s+येईल|जाऊ|जाण्यासाठी|जाणारी|गाडी|बस|कोणती\s+गाडी|कोणती\s+बस|कधी\s+हाय|कधी\s+आहे|मिळेल\s+का|भेटेल\s+का|आहे\s+का)?(?:\s+आहे)?(?:\.|\?|\u0964|$)',
            norm_mr,
            re.IGNORECASE
        )
        if m_mr:
            cand = self._clean_token(m_mr.group(1))
            cand = re.sub(r'^(?:मी\s+मला|मला\s+मी|मी\s+आता\s+मला|मी\s+ना\s+मला|मी\s+|मला\s+ना\s+|मला\s+)\s*', '', cand).strip()
            last_tok = cand.split()[-1].lower() if cand.split() else ''
            if cand and cand not in ["बस", "तिकीट", "पास", "हॉस्पिटल", "रुग्णालय", "कसे", "कुठे"] and cand.lower() not in invalid_dest_words and last_tok not in invalid_dest_words and len(cand) >= 2:
                # If no explicit travel verb was present, verify cand is at least recognized by stops registry
                has_verb = any(v in norm_mr for v in ["जायचे", "जायचं", "जायचेय", "जायचंय", "पोहोचायचे", "पोहोचायचं", "निघायचे", "निघायचं"])
                if not has_verb:
                    from backend.app.services.stops_registry import stops_registry
                    match = stops_registry.resolve(cand)
                    if not match or not match.matched_station_ids:
                        return None
                return cand

        m_mr2 = re.search(r'(?:आता\s+)?(?:मला\s+)?([a-zA-Z0-9\u0900-\u097F\s]+?)\s+(?:जायचे|जायचं|जायचेय|जायचंय|पोहोचायचे|पोहोचायचं|निघायचे|निघायचं)(?:\s+आहे)?(?:\.|\?|\u0964|$)', norm_mr, re.IGNORECASE)
        if m_mr2:
            cand = self._clean_token(m_mr2.group(1))
            cand = re.sub(r'^(?:मी\s+मला|मला\s+मी|मी\s+आता\s+मला|मी\s+ना\s+मला|मी\s+|मला\s+ना\s+|मला\s+)\s*', '', cand).strip()
            last_tok = cand.split()[-1].lower() if cand.split() else ''
            if cand and cand not in ["बस", "तिकीट", "पास", "हॉस्पिटल", "रुग्णालय", "कसे", "कुठे"] and cand.lower() not in invalid_dest_words and last_tok not in invalid_dest_words and len(cand) >= 2:
                return cand
            cand = re.sub(r'^(?:मी\s+मला|मला\s+मी|मी\s+आता\s+मला|मी\s+ना\s+मला|मी\s+|मला\s+ना\s+|मला\s+)\s*', '', cand).strip()
            last_tok = cand.split()[-1].lower() if cand.split() else ''
            if cand and cand not in ["बस", "तिकीट", "पास", "हॉस्पिटल", "रुग्णालय", "कसे", "कुठे"] and cand.lower() not in invalid_dest_words and last_tok not in invalid_dest_words and len(cand) >= 2:
                return cand

        # Hindi patterns:
        m_hi = re.search(r'(?:अब\s+)?(?:मुझे\s+|हमको\s+|हमे\s+)?([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:जाना\s+है|पहुंचना\s+है|ले\s+चलो|जाना)(?:\.|\?|\u0964|$)', norm, re.IGNORECASE)
        if m_hi:
            cand = self._clean_token(m_hi.group(1))
            cand = re.sub(r'^(?:मुझे\s+|हमको\s+|हमे\s+|अब\s+)', '', cand).strip()
            if cand and cand not in ["बस", "टिकट", "पास", "अस्पताल"] and cand.lower() not in invalid_dest_words and len(cand) >= 2:
                return cand

        # English patterns:
        m_en = re.search(r'(?:now\s+)?(?:take\s+me\s+to|i\s+want\s+to\s+go\s+to|how\s+to\s+reach|how\s+can\s+i\s+get\s+to|travel\s+to|go\s+to|to)\s+([a-zA-Z0-9\s]+?)(?:\s+please)?(?:\.|\?|$)', norm, re.IGNORECASE)
        if m_en:
            cand = self._clean_token(m_en.group(1))
            if cand and cand not in ["bus", "ticket", "pass", "hospital"] and len(cand) >= 2:
                return cand

        return None

    def _extract_single_origin(self, text: str) -> Optional[str]:
        """Extracts single origin place token when user specifies origin update without destination."""
        norm = text.strip()

        # Standing and location declaration pattern (takes precedence for standing queries)
        m_standing = re.search(
            r'(?:मी|आम्ही|आपण|i(?:\x27m|m|\s+am)|मैं|हम)\s*(?:आता|currently|अभी)?\s*([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:जवळ|येथे|इथे|वर|पाशी|मध्ये|at|near|around|in|के\s+पास|पर|में|पे)\s*(?:उभा|उभी|उभे|थांबलो|थांबले|थांबला|standing|waiting|खड़ा|खड़ी|खड़े|रुका|रुकी)?\s*(?:आहे|आहोत|हाय|हूँ|हैं|है|फक्त)?',
            norm,
            re.IGNORECASE
        )
        if m_standing:
            cand = self._clean_token(m_standing.group(1))
            if cand and cand not in ["बस", "तिकीट", "पास", "कसे", "कुठे", "करंट"] and len(cand) >= 2:
                return cand

        # Marathi affix patterns: 'मला [Stop] वरून / पासून / तून जायचे आहे' or '[Stop] वरून'
        m_affix = re.search(r'(?:मला\s+)?([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:वरून|पा(?:सू|सु)न|तून|हून|कडून|\b(?:से|se)\b)(?:\s+(?:जायचे|जायचं|निघायचे|निघायचं|प्रवास|सुरू|जाना|travel).*)?$', norm, re.IGNORECASE)
        if m_affix:
            cand = self._clean_token(m_affix.group(1))
            if cand and cand not in ["बस", "तिकीट", "पास", "कसे", "कुठे"]:
                return cand

        # Marathi patterns:
        m_mr = re.search(r'(?:आता\s+)?(?:मी|आम्ही)\s+(?:सध्या\s+)?([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:जवळ|येथे|इथे|वरून|थेट)\s*(?:आहे|आहोत|निघतो|निघतोय|आलो|आलोय)?(?:\.|$)', norm, re.IGNORECASE)
        if m_mr:
            cand = self._clean_token(m_mr.group(1))
            if cand and cand not in ["बस", "तिकीट"]:
                return cand

        # Hindi patterns:
        m_hi = re.search(r'(?:अब\s+)?(?:मैं|हम)\s+(?:अभी\s+)?([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:के\s+पास|पर|में|से)\s*(?:हूँ|हैं)?(?:\.|$)', norm, re.IGNORECASE)
        if m_hi:
            cand = self._clean_token(m_hi.group(1))
            if cand and cand not in ["बस", "टिकट"]:
                return cand

        # English patterns:
        m_en = re.search(r'(?:now\s+)?(?:i\s+am|i\x27m|we\s+are)\s+(?:currently\s+|now\s+)?(?:at|near|around|in|from)\s+([a-zA-Z0-9\s]+?)(?:\.|$)', norm, re.IGNORECASE)
        if m_en:
            cand = self._clean_token(m_en.group(1))
            if cand and cand not in ["bus", "ticket"]:
                return cand

        return None

    def _extract_origin_destination(self, text: str) -> Optional[Tuple[str, str]]:
        """Extracts origin and destination place tokens from natural language input."""
        # Never parse genuine transit pass queries as origin-destination travel pairs
        if self.is_genuine_bus_pass_query(text):
            return None

        norm = re.sub(r'(?<=[a-zA-Z0-9\u0900-\u097F])\.(?=[a-zA-Z0-9\u0900-\u097F]|\s|$)', '', text.strip())
        invalid_dest_particles = {
            "पण", "का", "ना", "तर", "की", "हो", "नाही", "also", "too", "bus", "बस", "गाडी", "रूट", "ते", "तो", "ती",
            "गो", "go", "to", "टू", "वॉन्ट", "want", "आय वॉन्ट", "i want", "जाणे", "जा", "येणे", "ये", "जाना", "आना", "जाना है",
            "जाणार", "जाणार आहे", "निघणार", "निघणार आहे", "जाता", "येता", "जाते", "येते", "जातो", "येतो",
            "मला", "आम्हाला", "त्याला", "तिला", "तुम्हाला", "मी", "आम्ही", "आपण", "मासिक", "दैनिक", "साप्ताहिक", "त्रैमासिक", "अर्धवार्षिक", "पास", "pass", "तिकीट", "तिकिट", "ticket", "ओपन", "open"
        }

        # Pattern 0A: Natural standing with destination:
        # e.g., "मी आता केबीटी सर्कलजवळ उभा आहे, मला निमाणीला जायचं आहे"
        m_standing_dest = re.search(
            r'(?:मी|आम्ही|आपण|i(?:\x27m|m|\s+am)|मैं|हम)\s*(?:आता|currently|अभी)?\s*([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:जवळ|येथे|इथे|वर|पाशी|मध्ये|at|near|around|in|के\s+पास|पर|में|पे)\s+(?:उभा|उभी|उभे|थांबलो|थांबले|थांबला|standing|waiting|खड़ा|खड़ी|खड़े|रुका|रुकी)\s*(?:आहे|आहोत|हाय|हूँ|हैं|है)?\s*[,;]?\s*(?:मला|आम्हाला|मला\s+ना|मला\s+जरा|i\s+want\s+to\s+go\s+to|want\s+to\s+go\s+to|need\s+to\s+reach|मुझे|हमे)?\s*([a-zA-Z0-9\u0900-\u097F\s]+?)(?:ला|कडे|पर्यंत|\bस\b|to|तक|जाना\s+है|जाना|जायचंय|जायचे\s+आहे|जायचं\s+आहे|पोहोचायचे\s+आहे|जायचं|जायचे)',
            norm,
            re.IGNORECASE
        )
        if m_standing_dest:
            orig = self._clean_token(m_standing_dest.group(1))
            dest = self._clean_token(m_standing_dest.group(2))
            if dest.lower() not in invalid_dest_particles and len(dest) >= 2 and len(orig) >= 2:
                return orig, dest

        # Pattern 0: Marathi Inverted: "[Dest] ला (जायचंय/जायचे आहे...) [Orig] वरून / पासून / तून / हून / कडून (trailing query)"
        # e.g., "अहो दादा, मला ना जरा सीबीएसला जायचंय, अंबडवरून कोणती गाडी भेटेल?"
        m_mr_inv = re.search(
            r'([a-zA-Z0-9\u0900-\u097F\s]+?)(?:ला|कडे|पर्यंत)\s*(?:जायचंय|जायचे आहे|जायचं आहे|पोहोचायचे आहे|जायचं|जायचे)?[,\s]+([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:वरून|वरनं|वरन|पा(?:सू|सु)न|तून|हून|कडून)',
            norm,
            re.IGNORECASE
        )
        if m_mr_inv:
            dest_cand = self._clean_token(m_mr_inv.group(1))
            orig_cand = self._clean_token(m_mr_inv.group(2))
            if (
                dest_cand.lower() not in invalid_dest_particles
                and len(dest_cand) >= 2
                and len(orig_cand) >= 2
                and not orig_cand.lower().startswith("ही बस")
            ):
                return orig_cand, dest_cand

        # Pattern 1: English inverted: "how can I reach / get to / go to / travel to [Dest] from [Orig]"
        m_inv = re.search(r'(?:how\s+(?:can\s+i|to|do\s+i)?\s*)?(?:reach|get\s+to|go\s+to|travel\s+to)\s+([a-zA-Z\s]+?)\s+from\s+([a-zA-Z\s]+)', norm, re.IGNORECASE)
        if m_inv:
            orig = self._clean_token(m_inv.group(2))
            dest = self._clean_token(m_inv.group(1))
            if dest.lower() not in invalid_dest_particles and len(dest) >= 2 and len(orig) >= 2:
                return orig, dest

        # Pattern 2: English standard: "(travel) from [Orig] to [Dest]"
        m_from_to = re.search(r'(?:travel\s+)?from\s+([a-zA-Z0-9\u0900-\u097F\s]+?)\s+to\s+([a-zA-Z0-9\u0900-\u097F\s]+)', norm, re.IGNORECASE)
        if m_from_to:
            orig = self._clean_token(m_from_to.group(1))
            dest = self._clean_token(m_from_to.group(2))
            if dest.lower() not in invalid_dest_particles and len(dest) >= 2 and len(orig) >= 2:
                return orig, dest

        # Pattern 3: Marathi & Roman Marathi: "[Orig] वरून / पासून / तून / हून / कडून / pasun / varun (ते/to/टू) [Dest] (ला / कडे / पर्यंत / स / paryant) (trailing query/verb)"
        m_mr = re.search(
            r'([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:वरून|वरनं|वरन|पा(?:सू|सु)न|तून|हून|कडून|\bpasun\b|\bpaasun\b|\bvarun\b|\bvaroon\b|\bkadun\b)\s+(?:ते\s+|to\s+|टू\s+|\bte\s+)?([a-zA-Z0-9\u0900-\u097F\s]+?)(?:ला|कडे|पर्यंत|\bस\b|\bparyant\b|\bla\b|\bkade\b)?(?:\s+(?:जाण्यासाठी|जायचे|जायचं|जायचेय|जायचंय|जावे|जाणार|जाणारी|जाणाऱ्या|जाणाऱ्या\s+बसमध्ये|साठी|जा|पाहिजे|निघा|पोहोच|कसे|कोणती|कोणत्या|कोणता|बस|गाडी|उपलब्ध|आहे|जाते|का|bus|kadhi|kiti|kasa|timing|fare|tikit|bhade|ahe|aahe|hai|\?|\.|$).*)?$',
            norm,
            re.IGNORECASE
        )
        if m_mr:
            orig = self._clean_token(m_mr.group(1))
            dest = self._clean_token(m_mr.group(2))
            if (
                dest.lower() not in invalid_dest_particles
                and len(dest) >= 2
                and len(orig) >= 2
                and not orig.lower().startswith("ही बस")
                and not orig.lower().startswith("ही गाडी")
            ):
                return orig, dest

        # Pattern 4: Marathi/Hindi/Roman: "[Orig] ते/to/टू/te [Dest]"
        m_te = re.search(
            r'([a-zA-Z0-9\u0900-\u097F\s]+?)\s+(?:ते|to|टू|\bte\b)\s+([a-zA-Z0-9\u0900-\u097F\s]+?)(?:ला|कडे|पर्यंत|\bस\b|\bparyant\b|\bla\b|\bkade\b)?(?:\s+(?:जाण्यासाठी|जायचे|जायचं|जायचेय|जायचंय|जावे|जाणार|जाणारी|जाणाऱ्या|जाणाऱ्या\s+बसमध्ये|साठी|पाहिजे|बस|गाडी|उपलब्ध|आहे|जाते|direct|available|hai|kya|bus|kadhi|kiti|tikit|bhade|fare|timing|time|ahe|aahe|\?|\.|$).*)?$',
            norm,
            re.IGNORECASE
        )
        if m_te:
            orig = self._clean_token(m_te.group(1))
            dest = self._clean_token(m_te.group(2))
            if (
                dest.lower() not in invalid_dest_particles
                and orig.lower() not in invalid_dest_particles
                and len(dest) >= 2
                and len(orig) >= 2
            ):
                return orig, dest

        # Pattern 5: Hindi: "[Orig] से [Dest] तक / को / के लिए"
        m_hi = re.search(
            r'([a-zA-Z0-9\u0900-\u097F\s]+?)\s+(?:से|se)\s+([a-zA-Z0-9\u0900-\u097F\s]+?)\s*(?:तक|को|के\s*लिए|का|ke\s*liye|tak|ko|ka)?(?:\s+(?:next|bus|गाडी|जाना|किराया|kiraya|kitna|kab|कधी|किती|time|वेळ|hai|lagega).*)?[\s\?\.!]*$',
            norm,
            re.IGNORECASE
        )
        if m_hi:
            orig = self._clean_token(m_hi.group(1))
            dest = self._clean_token(m_hi.group(2))
            if dest.lower() not in invalid_dest_particles and len(dest) >= 2 and len(orig) >= 2:
                return orig, dest

        # Pattern 6: Consecutive stops with transit verb/noun: e.g. "सीबीएस नाशिक रोड बस", "सीबीएस नाशिक रोड जाणाऱ्या बसमध्ये"
        m_consec = re.search(
            r'([a-zA-Z0-9\u0900-\u097F\s]+?)\s+([a-zA-Z0-9\u0900-\u097F\s]+?)\s+(?:जाणाऱ्या\s*(?:बसमध्ये|बस|गाडीत|गाडी)?|जाणार|जाणारी\s*(?:बस|गाडी)?|जाने\s*वाली\s*(?:बस|गाड़ी)?|बस|गाडी|गाड़ी)\b',
            norm,
            re.IGNORECASE
        )
        if m_consec:
            c_orig = self._clean_token(m_consec.group(1))
            c_dest = self._clean_token(m_consec.group(2))
            res_o = route_engine.resolve_place(c_orig)
            res_d = route_engine.resolve_place(c_dest)
            if (
                res_o.matched_station_ids
                and res_d.matched_station_ids
                and set(res_o.matched_station_ids) != set(res_d.matched_station_ids)
                and c_dest.lower() not in invalid_dest_particles
                and c_orig.lower() not in invalid_dest_particles
            ):
                return c_orig, c_dest

        return None


# Global singleton
context_engine = ContextEngine()
