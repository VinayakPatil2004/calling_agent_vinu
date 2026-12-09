"""
Cross-Worker Booking Event Broker (Redis Pub/Sub + Local SSE Fanout).

Architecture:
- Each Uvicorn worker maintains one dedicated `redis.asyncio` Pub/Sub listener
  subscribed to `citylinc:booking_events:v1` (`BOOKING_EVENTS_CHANNEL`).
- Committed booking/slot/center changes publish minimal, PII-free versioned
  JSON envelopes to Redis after SQLite transactions commit cleanly.
- Redis fans out published messages to every subscribed worker; each worker
  forwards received events to its own connected Admin SSE client queues.
- Bounded per-worker `event_id` deduplication prevents duplicate delivery across
  normal Pub/Sub loopback and reconnect fallback transitions.
- When Redis is unconfigured (`REDIS_URL` empty in local/dev) or temporarily
  unreachable, the broker degrades gracefully to local SSE fanout without
  blocking or failing committed SQLite bookings.
"""
from __future__ import annotations

import asyncio
import collections
from datetime import datetime, timezone
import json
import logging
import os
import re
import threading
from typing import Any, Callable, Dict, Optional, Set, Tuple
from urllib.parse import urlsplit, urlunsplit
import uuid

from backend.app.core.config import settings, validate_redis_url_safety
from backend.app.core.metrics import runtime_metrics

logger = logging.getLogger("citylinc.booking.events")

try:
    import redis as sync_redis
    import redis.asyncio as async_redis
    HAS_REDIS = True
except ImportError:
    sync_redis = None  # type: ignore[assignment]
    async_redis = None  # type: ignore[assignment]
    HAS_REDIS = False

BOOKING_EVENTS_CHANNEL = "citylinc:booking_events:v1"
BOOKING_EVENT_SCHEMA_VERSION = "1.0"

# Strict non-PII allowlist for event data transmitted over Redis Pub/Sub & SSE.
_SAFE_BOOKING_EVENT_PAYLOAD_KEYS = frozenset(
    {
        "booking_id",
        "booking_ref",
        "center_id",
        "slot_id",
        "from_slot_id",
        "slot_date",
        "status",
        "generated_count",
        "expired_holds",
    }
)

_SENSITIVE_VALUE_PATTERNS = (
    re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)"),
    re.compile(r"rediss?://[^\s]*@", re.IGNORECASE),
    re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
)

_MAX_SSE_QUEUE_SIZE = 100


def _redact_redis_url(redis_url: Optional[str]) -> str:
    raw = str(redis_url or "").strip()
    if not raw:
        return "<unset>"
    try:
        parsed = urlsplit(raw)
        if not parsed.scheme or not parsed.netloc:
            return "<redacted>"
        host = parsed.hostname or "unknown"
        port = f":{parsed.port}" if parsed.port else ""
        if parsed.password is not None or parsed.username:
            user = parsed.username or ""
            auth = f"{user}:***@" if user else ":***@"
        else:
            auth = ""
        return urlunsplit((parsed.scheme, f"{auth}{host}{port}", parsed.path or "", "", ""))
    except Exception:
        return "<redacted>"


def sanitize_booking_event_payload(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Filters event payload to minimal non-PII operational identifiers/counts.
    Strips phone numbers, applicant details, caller IDs, transcripts, tokens,
    and Redis credentials.
    """
    if not isinstance(payload, dict):
        return {}

    clean: Dict[str, Any] = {}
    for key, value in payload.items():
        if key not in _SAFE_BOOKING_EVENT_PAYLOAD_KEYS:
            continue
        if value is None or isinstance(value, (bool, int, float)):
            clean[key] = value
            continue
        if isinstance(value, str):
            text = value.strip()
            if not text:
                continue
            if any(pat.search(text) for pat in _SENSITIVE_VALUE_PATTERNS):
                continue
            clean[key] = text[:128]
    return clean


def build_booking_event_envelope(
    event_type: str,
    payload: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Builds a versioned, uniquely identified, PII-free booking event envelope."""
    clean_event = str(event_type or "").strip() or "booking.updated"
    now_iso = datetime.now(timezone.utc).isoformat()
    return {
        "event_id": str(uuid.uuid4()),
        "schema_version": BOOKING_EVENT_SCHEMA_VERSION,
        "event": clean_event,
        "timestamp": now_iso,
        "published_at": now_iso,
        "data": sanitize_booking_event_payload(payload),
    }


async def _close_maybe_async(resource: Any, *, prefer_aclose: bool = True) -> None:
    if resource is None:
        return
    try:
        close_fn = getattr(resource, "aclose", None) if prefer_aclose else None
        if close_fn is None:
            close_fn = getattr(resource, "close", None)
        if close_fn is None:
            return
        res = close_fn()
        if asyncio.iscoroutine(res):
            await res
    except Exception:
        pass


class BookingEventBroker:
    """
    Multi-worker Admin SSE booking event broker backed by Redis Pub/Sub.

    Preserves the local `subscribe(loop)`, `unsubscribe(loop, queue)`, and
    `publish(event_type, payload)` interface for zero-config unit tests while
    supporting dedicated per-worker Redis Pub/Sub subscriptions across 4+
    Uvicorn worker processes.
    """

    def __init__(
        self,
        *,
        redis_url: Optional[str] = None,
        channel: str = BOOKING_EVENTS_CHANNEL,
        worker_id: Optional[str] = None,
        sync_client_factory: Optional[Callable[[str], Any]] = None,
        async_client_factory: Optional[Callable[[str], Any]] = None,
        max_seen_ids: int = 2048,
        reconnect_base_delay: float = 0.25,
        reconnect_max_delay: float = 10.0,
        socket_timeout: float = 1.0,
    ) -> None:
        self._explicit_redis_url = redis_url
        self.channel = str(channel or BOOKING_EVENTS_CHANNEL).strip() or BOOKING_EVENTS_CHANNEL
        self.worker_id = worker_id or f"worker_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self._sync_client_factory = sync_client_factory
        self._async_client_factory = async_client_factory
        self._max_seen_ids = max(64, int(max_seen_ids))
        self._reconnect_base_delay = max(0.01, float(reconnect_base_delay))
        self._reconnect_max_delay = max(self._reconnect_base_delay, float(reconnect_max_delay))
        self._socket_timeout = max(0.1, float(socket_timeout))

        self._lock = threading.Lock()
        self._subscribers: Set[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._seen_event_ids: "collections.OrderedDict[str, None]" = collections.OrderedDict()

        self._sync_lock = threading.Lock()
        self._sync_client: Any = None
        self._sync_client_url: Optional[str] = None

        self._state_lock = threading.Lock()
        self._is_running = False
        self._subscriber_connected = False
        self._subscriber_state = "standalone"
        self._last_error: Optional[str] = None
        self._reconnect_count = 0

        self._subscriber_task: Optional[asyncio.Task] = None
        self._ready_event: Optional[asyncio.Event] = None
        self._initial_probe_event: Optional[asyncio.Event] = None
        self._lifecycle_loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def redis_url(self) -> str:
        raw = self._explicit_redis_url if self._explicit_redis_url is not None else settings.REDIS_URL
        return str(raw or "").strip()

    @property
    def is_redis_configured(self) -> bool:
        if self._sync_client_factory is not None or self._async_client_factory is not None:
            return True
        return bool(HAS_REDIS and self.redis_url)

    @property
    def is_subscriber_connected(self) -> bool:
        with self._state_lock:
            return self._subscriber_connected

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def _safe_error_text(self, exc: Exception) -> str:
        msg = str(exc or "").strip()
        url = self.redis_url
        if url and "@" in url:
            try:
                parsed = urlsplit(url)
                if parsed.password:
                    msg = msg.replace(parsed.password, "***")
            except Exception:
                pass
        for pat in _SENSITIVE_VALUE_PATTERNS:
            msg = pat.sub("<redacted>", msg)
        return msg[:200] or type(exc).__name__

    def _ensure_loop_events(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._ready_event is None or self._lifecycle_loop is not loop:
            self._lifecycle_loop = loop
            self._ready_event = asyncio.Event()
            self._initial_probe_event = asyncio.Event()

    async def start(self) -> None:
        """Starts this worker's dedicated Redis Pub/Sub subscriber task."""
        loop = asyncio.get_running_loop()
        self._ensure_loop_events(loop)

        if self._subscriber_task is not None and not self._subscriber_task.done():
            return

        if not self.is_redis_configured:
            with self._state_lock:
                self._is_running = False
                self._subscriber_connected = False
                self._subscriber_state = "standalone"
                self._last_error = None
            assert self._ready_event is not None and self._initial_probe_event is not None
            self._ready_event.set()
            self._initial_probe_event.set()
            return

        if self._async_client_factory is None:
            ok_url, reason_url = validate_redis_url_safety(self.redis_url, require_password=False)
            if not ok_url:
                with self._state_lock:
                    self._is_running = False
                    self._subscriber_connected = False
                    self._subscriber_state = "degraded"
                    self._last_error = reason_url
                assert self._ready_event is not None and self._initial_probe_event is not None
                self._ready_event.clear()
                self._initial_probe_event.set()
                logger.warning(
                    "[BookingEvents] Worker %s invalid REDIS_URL (%s); operating in local fallback mode.",
                    self.worker_id,
                    reason_url,
                )
                return

        assert self._ready_event is not None and self._initial_probe_event is not None
        self._ready_event.clear()
        self._initial_probe_event.clear()
        with self._state_lock:
            self._is_running = True
            self._subscriber_connected = False
            self._subscriber_state = "connecting"
            self._last_error = None

        self._subscriber_task = asyncio.create_task(
            self._listen_loop(),
            name=f"booking-events-sub-{self.worker_id}",
        )

    async def wait_until_ready(self, timeout: float = 3.0) -> bool:
        """Waits up to `timeout` seconds for Redis Pub/Sub subscription readiness."""
        if not self.is_redis_configured:
            return True
        if self._ready_event is None:
            return False
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=max(0.01, float(timeout)))
            return True
        except asyncio.TimeoutError:
            return False

    async def wait_until_initial_attempt(self, timeout: float = 1.5) -> bool:
        """Waits briefly for the initial subscribe attempt to either connect or fail safely."""
        if not self.is_redis_configured:
            return True
        if self._initial_probe_event is None:
            return False
        try:
            await asyncio.wait_for(self._initial_probe_event.wait(), timeout=max(0.01, float(timeout)))
        except asyncio.TimeoutError:
            pass
        return self.is_subscriber_connected

    async def stop(self) -> None:
        """Stops the Pub/Sub subscriber task cleanly and closes dedicated Redis clients."""
        with self._state_lock:
            self._is_running = False
            self._subscriber_connected = False
            self._subscriber_state = "stopped"

        if self._ready_event is not None:
            self._ready_event.clear()
        if self._initial_probe_event is not None:
            self._initial_probe_event.set()

        task = self._subscriber_task
        self._subscriber_task = None
        if task is not None:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        self._reset_sync_client()

    def _create_async_client(self) -> Any:
        if self._async_client_factory is not None:
            return self._async_client_factory(self.redis_url)
        if async_redis is None:
            raise RuntimeError("redis.asyncio package is unavailable")
        return async_redis.from_url(
            self.redis_url,
            decode_responses=True,
            socket_connect_timeout=self._socket_timeout,
            health_check_interval=15,
        )

    def _get_or_create_sync_client(self) -> Any:
        target_url = self.redis_url
        with self._sync_lock:
            if self._sync_client is not None and self._sync_client_url == target_url:
                return self._sync_client
            if self._sync_client is not None:
                try:
                    self._sync_client.close()
                except Exception:
                    pass
                self._sync_client = None
            if self._sync_client_factory is not None:
                client = self._sync_client_factory(target_url)
            else:
                if sync_redis is None:
                    raise RuntimeError("redis package is unavailable")
                ok_url, reason_url = validate_redis_url_safety(target_url, require_password=False)
                if not ok_url:
                    raise ValueError(reason_url)
                client = sync_redis.Redis.from_url(
                    target_url,
                    decode_responses=True,
                    socket_connect_timeout=self._socket_timeout,
                    socket_timeout=self._socket_timeout,
                )
            self._sync_client = client
            self._sync_client_url = target_url
            return client

    def _reset_sync_client(self) -> None:
        with self._sync_lock:
            client = self._sync_client
            self._sync_client = None
            self._sync_client_url = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    async def _close_async_resources(self, pubsub: Any, client: Any) -> None:
        if pubsub is not None:
            try:
                unsub = getattr(pubsub, "unsubscribe", None)
                if unsub is not None:
                    res = unsub(self.channel)
                    if asyncio.iscoroutine(res):
                        await asyncio.wait_for(res, timeout=0.5)
            except Exception:
                pass
            await _close_maybe_async(pubsub, prefer_aclose=True)
        await _close_maybe_async(client, prefer_aclose=True)

    async def _listen_loop(self) -> None:
        retry_delay = self._reconnect_base_delay
        loop = asyncio.get_running_loop()

        while True:
            with self._state_lock:
                if not self._is_running:
                    break
                self._subscriber_state = "connecting"

            client = None
            pubsub = None
            try:
                client = self._create_async_client()
                pubsub = client.pubsub(ignore_subscribe_messages=True)
                await pubsub.subscribe(self.channel)

                with self._state_lock:
                    if not self._is_running:
                        break
                    self._subscriber_connected = True
                    self._subscriber_state = "connected"
                    self._last_error = None

                retry_delay = self._reconnect_base_delay
                self._ensure_loop_events(loop)
                assert self._ready_event is not None and self._initial_probe_event is not None
                self._ready_event.set()
                self._initial_probe_event.set()
                logger.info(
                    "[BookingEvents] Worker %s subscribed to Redis channel '%s' (%s).",
                    self.worker_id,
                    self.channel,
                    _redact_redis_url(self.redis_url),
                )

                while True:
                    with self._state_lock:
                        if not self._is_running:
                            break
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if message and message.get("type") == "message":
                        self._handle_pubsub_message(message.get("data"))
                    elif message is None:
                        await asyncio.sleep(0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                safe_err = self._safe_error_text(exc)
                with self._state_lock:
                    should_retry = self._is_running
                    self._subscriber_connected = False
                    self._subscriber_state = "reconnecting" if should_retry else "stopped"
                    self._last_error = f"{type(exc).__name__}: {safe_err}"
                    if should_retry:
                        self._reconnect_count += 1
                self._ensure_loop_events(loop)
                assert self._ready_event is not None and self._initial_probe_event is not None
                self._ready_event.clear()
                self._initial_probe_event.set()

                if not should_retry:
                    break

                runtime_metrics.inc_booking_subscriber_reconnect()
                logger.warning(
                    "[BookingEvents] Worker %s Pub/Sub disconnected (%s); reconnecting in %.2fs.",
                    self.worker_id,
                    self._last_error,
                    retry_delay,
                )
            finally:
                with self._state_lock:
                    self._subscriber_connected = False
                await self._close_async_resources(pubsub, client)

            with self._state_lock:
                if not self._is_running:
                    break
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2.0, self._reconnect_max_delay)

    def _handle_pubsub_message(self, raw_data: Any) -> None:
        if raw_data is None:
            return
        if isinstance(raw_data, bytes):
            try:
                raw_data = raw_data.decode("utf-8")
            except Exception:
                return
        if isinstance(raw_data, str):
            try:
                parsed = json.loads(raw_data)
            except Exception:
                return
        elif isinstance(raw_data, dict):
            parsed = raw_data
        else:
            return

        if not isinstance(parsed, dict) or not parsed.get("event"):
            return

        envelope = {
            "event_id": str(parsed.get("event_id") or uuid.uuid4()),
            "schema_version": str(parsed.get("schema_version") or BOOKING_EVENT_SCHEMA_VERSION),
            "event": str(parsed.get("event") or "booking.updated"),
            "timestamp": str(parsed.get("timestamp") or parsed.get("published_at") or datetime.now(timezone.utc).isoformat()),
            "published_at": str(parsed.get("published_at") or parsed.get("timestamp") or datetime.now(timezone.utc).isoformat()),
            "data": sanitize_booking_event_payload(parsed.get("data")),
        }
        runtime_metrics.inc_booking_event_received()
        self._dispatch_local(envelope)

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=_MAX_SSE_QUEUE_SIZE)
        with self._lock:
            self._subscribers.add((loop, q))
        return q

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.discard((loop, q))

    def publish(self, event_type: str, payload: Dict[str, Any]) -> None:
        envelope = build_booking_event_envelope(event_type, payload)

        if not self.is_redis_configured:
            self._dispatch_local(envelope)
            return

        encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        sub_connected = self.is_subscriber_connected
        published_to_redis = False

        try:
            client = self._get_or_create_sync_client()
            client.publish(self.channel, encoded)
            runtime_metrics.inc_booking_event_published()
            published_to_redis = True
        except Exception as exc:
            runtime_metrics.inc_booking_event_publish_failure()
            self._reset_sync_client()
            logger.warning(
                "[BookingEvents] Worker %s Redis publish failed (%s: %s); continuing with local fallback.",
                self.worker_id,
                type(exc).__name__,
                self._safe_error_text(exc),
            )

        # Avoid duplicate local delivery when Redis Pub/Sub subscriber will deliver
        # this event back to the originating worker; otherwise deliver locally once.
        if not published_to_redis or not sub_connected:
            self._dispatch_local(envelope)

    def _record_event_id_if_new(self, event_id: str) -> bool:
        if not event_id:
            return True
        if event_id in self._seen_event_ids:
            self._seen_event_ids.move_to_end(event_id)
            return False
        self._seen_event_ids[event_id] = None
        while len(self._seen_event_ids) > self._max_seen_ids:
            self._seen_event_ids.popitem(last=False)
        return True

    def _dispatch_local(self, envelope: Dict[str, Any]) -> bool:
        event_id = str(envelope.get("event_id") or "")
        with self._lock:
            if not self._record_event_id_if_new(event_id):
                return False
            subs = list(self._subscribers)

        for loop, q in subs:
            if loop.is_closed():
                self.unsubscribe(loop, q)
                continue
            try:
                loop.call_soon_threadsafe(self._safe_put, q, envelope)
            except Exception:
                runtime_metrics.inc_booking_sse_delivery_failure()
                self.unsubscribe(loop, q)
        return True

    @staticmethod
    def _safe_put(q: asyncio.Queue, message: Dict[str, Any]) -> None:
        if q.full():
            try:
                q.get_nowait()
                runtime_metrics.inc_booking_sse_delivery_failure()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(message)
        except asyncio.QueueFull:
            runtime_metrics.inc_booking_sse_delivery_failure()

    def get_health_status(self) -> Dict[str, Any]:
        with self._state_lock:
            return {
                "worker_id": self.worker_id,
                "channel": self.channel,
                "mode": "redis_pubsub" if self.is_redis_configured else "local_only",
                "subscriber_state": self._subscriber_state,
                "subscriber_connected": self._subscriber_connected,
                "reconnect_count": self._reconnect_count,
                "local_subscribers": self.subscriber_count,
                "redis_url": _redact_redis_url(self.redis_url) if self.redis_url else None,
                "last_error": self._last_error,
            }
