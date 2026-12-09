"""
Lightweight Thread-Safe Runtime Operational Metrics for `/metrics`.

Safety constraints:
- Never stores phone numbers, caller IDs, booking references, or transcript content.
- Strictly bounded label cardinality; all counters/histograms reflect real observed runtime events.
"""
from __future__ import annotations

import threading
from typing import Dict, Tuple


_TURN_BUCKETS_MS: Tuple[float, ...] = (50.0, 100.0, 350.0, 1000.0, 5000.0)


class RuntimeMetricsRegistry:
    """In-process runtime telemetry backing Prometheus `/metrics` output."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._call_turns_total: int = 0
        self._turn_duration_sum_ms: float = 0.0
        self._turn_duration_count: int = 0
        self._turn_buckets: Dict[float, int] = {b: 0 for b in _TURN_BUCKETS_MS}
        self._session_lock_failures_total: int = 0
        self._sqlite_busy_retries_total: int = 0
        self._redis_connection_errors_total: int = 0
        self._booking_events_published_total: int = 0
        self._booking_events_received_total: int = 0
        self._booking_event_publish_failures_total: int = 0
        self._booking_subscriber_reconnects_total: int = 0
        self._booking_sse_delivery_failures_total: int = 0

    def observe_turn(self, duration_ms: float) -> None:
        safe_ms = max(0.0, float(duration_ms))
        with self._lock:
            self._call_turns_total += 1
            self._turn_duration_sum_ms += safe_ms
            self._turn_duration_count += 1
            for bound in _TURN_BUCKETS_MS:
                if safe_ms <= bound:
                    self._turn_buckets[bound] += 1

    def inc_session_lock_failure(self) -> None:
        with self._lock:
            self._session_lock_failures_total += 1

    def inc_sqlite_busy_retry(self) -> None:
        with self._lock:
            self._sqlite_busy_retries_total += 1

    def inc_redis_connection_error(self) -> None:
        with self._lock:
            self._redis_connection_errors_total += 1

    def inc_booking_event_published(self) -> None:
        with self._lock:
            self._booking_events_published_total += 1

    def inc_booking_event_received(self) -> None:
        with self._lock:
            self._booking_events_received_total += 1

    def inc_booking_event_publish_failure(self) -> None:
        with self._lock:
            self._booking_event_publish_failures_total += 1

    def inc_booking_subscriber_reconnect(self) -> None:
        with self._lock:
            self._booking_subscriber_reconnects_total += 1

    def inc_booking_sse_delivery_failure(self) -> None:
        with self._lock:
            self._booking_sse_delivery_failures_total += 1

    def snapshot(self) -> Dict[str, object]:
        with self._lock:
            return {
                "call_turns_total": self._call_turns_total,
                "turn_duration_sum_ms": round(self._turn_duration_sum_ms, 3),
                "turn_duration_count": self._turn_duration_count,
                "turn_buckets": dict(self._turn_buckets),
                "session_lock_failures_total": self._session_lock_failures_total,
                "sqlite_busy_retries_total": self._sqlite_busy_retries_total,
                "redis_connection_errors_total": self._redis_connection_errors_total,
                "booking_events_published_total": self._booking_events_published_total,
                "booking_events_received_total": self._booking_events_received_total,
                "booking_event_publish_failures_total": self._booking_event_publish_failures_total,
                "booking_subscriber_reconnects_total": self._booking_subscriber_reconnects_total,
                "booking_sse_delivery_failures_total": self._booking_sse_delivery_failures_total,
            }

    def reset_for_tests(self) -> None:
        with self._lock:
            self._call_turns_total = 0
            self._turn_duration_sum_ms = 0.0
            self._turn_duration_count = 0
            self._turn_buckets = {b: 0 for b in _TURN_BUCKETS_MS}
            self._session_lock_failures_total = 0
            self._sqlite_busy_retries_total = 0
            self._redis_connection_errors_total = 0
            self._booking_events_published_total = 0
            self._booking_events_received_total = 0
            self._booking_event_publish_failures_total = 0
            self._booking_subscriber_reconnects_total = 0
            self._booking_sse_delivery_failures_total = 0


runtime_metrics = RuntimeMetricsRegistry()
