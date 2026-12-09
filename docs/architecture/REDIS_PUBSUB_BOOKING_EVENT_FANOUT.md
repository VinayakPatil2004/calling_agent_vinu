# CityLinc Bus Pass Admin SSE — Redis Pub/Sub Multi-Worker Fanout Architecture

**Branch:** `feature/booking-redis-pubsub`
**Base Commit:** `c8a27c6868186a44ce89afe00a3a6459c8e79cb5`
**Channel:** `citylinc:booking_events:v1`
**Schema Version:** `1.0`

---

## 1. Objective & Design Constraints

CityLinc production runs `UVICORN_WORKERS=4` (`docker-compose.prod.yml`) behind a reverse proxy. Previously, `BookingEventBroker` was strictly process-local: an Admin SSE client subscribed to `/api/admin/bookings/stream` on Worker 2 missed live booking updates committed on Worker 1 until the frontend's 12-second polling fallback refreshed state.

This architecture enables real-time cross-worker Admin SSE event delivery across all four Uvicorn workers while:

- Keeping `UVICORN_WORKERS=4` (zero concurrency downgrade).
- Reusing the existing `citylinc-redis` (`redis:7-alpine`) service and `REDIS_URL` configuration (no new broker infrastructure).
- Preserving SQLite `BEGIN IMMEDIATE` persistence as the single source of truth.
- Preserving Admin JWT authentication, RBAC (`SUPER_ADMIN`, `OPERATIONS_MANAGER`, `AUDITOR_READ_ONLY`), `PASS_BOOKING_ENABLED=false` default, and the 12-second frontend polling fallback (`PassBookingsPage.jsx` / `subscribeBookingStream`).
- Keeping Voice Calling, STT, TTS, Gemini, and Exotel telephony unchanged.

---

## 2. Phase 0 Baseline Findings

1. **Post-Commit Emission:** All 11 `_emit_event(...)` call sites in `BusPassBookingService` (`create_center`, `update_center`, `create_slot`, `generate_slots`, `update_slot_capacity`, `set_slot_blocked`, `_reserve_booking`, `confirm_booking`, `_transition_status`, `reschedule_booking`, `expire_holds`) already run strictly outside `with self._immediate_tx() as conn:`, after SQLite commit succeeds. Any exception inside `_immediate_tx()` rolls back without emitting an event.
2. **SSE Contract Compatibility:** `/api/admin/bookings/stream` reads `{event, data}` dictionaries from each subscriber's `asyncio.Queue(maxsize=100)`. `PassBookingsPage.jsx` treats any non-`"connected"` SSE event as a cache-invalidation trigger (`setReloadTick(n + 1)`), then fetches authorized details via authenticated REST endpoints.
3. **Synchronous Publisher / Async Subscriber Split:** `BusPassBookingService` write methods execute synchronously (from FastAPI handlers and synchronous voice booking hooks), whereas SSE streams execute asynchronously on each worker's FastAPI event loop.

---

## 3. Multi-Worker Event Flow

```text
Worker 1 (SQLite BEGIN IMMEDIATE commit succeeds)
   │
   ▼  sync redis.Redis PUBLISH (dedicated publisher connection)
Redis Pub/Sub channel: citylinc:booking_events:v1
   │
   ├──► Worker 1 (dedicated redis.asyncio Pub/Sub listener) ─► Worker 1 local SSE queues
   ├──► Worker 2 (dedicated redis.asyncio Pub/Sub listener) ─► Worker 2 local SSE queues
   ├──► Worker 3 (dedicated redis.asyncio Pub/Sub listener) ─► Worker 3 local SSE queues
   └──► Worker 4 (dedicated redis.asyncio Pub/Sub listener) ─► Worker 4 local SSE queues
```

### Key Components

- **Module:** `backend/app/services/booking_event_broker.py` (re-exported via `backend/app/services/pass_booking_service.py` for full backward compatibility).
- **Dedicated Connections per Worker:**
  1. **Async Subscriber:** One per worker, started in FastAPI `lifespan()` via `await pass_booking_service.event_broker.start()`, subscribing exclusively to `citylinc:booking_events:v1` with `ignore_subscribe_messages=True`. Never shared with `SessionStore`, `SessionDistributedLock`, or `PolicyBroadcastService`.
  2. **Sync Publisher:** Thread-safe lazy `redis.Redis.from_url(..., decode_responses=True)` client with bounded `socket_connect_timeout` / `socket_timeout` (`1.0s` default) used exclusively for `PUBLISH` after transaction commit.
- **Lifecycle & Shutdown (`backend/app/main.py`):**
  - Startup calls `start()` and awaits bounded `wait_until_initial_attempt(timeout=1.5)` without failing startup if Redis Pub/Sub is degraded (fail-open for SSE fanout so booking APIs and REST polling remain operational).
  - Shutdown calls `await pass_booking_service.event_broker.stop()`, canceling the single subscriber task cleanly and closing both `pubsub` (`unsubscribe` + `aclose`) and Redis clients without resource leaks.

---

## 4. Duplicate Delivery Prevention

- When the originating worker's Redis Pub/Sub subscriber is connected (`is_subscriber_connected == True`) and `PUBLISH` succeeds, `publish()` does **not** also call `_dispatch_local(envelope)`: Redis delivers the message back through the worker's Pub/Sub listener once.
- When `REDIS_URL` is unconfigured (unit-test/standalone mode), or when Redis `PUBLISH` fails or the local subscriber is reconnecting, `publish()` falls back safely to `_dispatch_local(envelope)`.
- Every worker tracks a bounded LRU `OrderedDict` of recently dispatched `event_id` UUIDs (`max_seen_ids=2048`) under `self._lock`, enforcing at-most-once local SSE queue delivery even across reconnect boundary races.

---

## 5. PII & Secret Hygiene

- `sanitize_booking_event_payload()` enforces an explicit key allowlist:
  `booking_id`, `booking_ref`, `center_id`, `slot_id`, `from_slot_id`, `slot_date`, `status`, `generated_count`, `expired_holds`.
- Regex guards drop string values containing Indian mobile numbers (`6-9xxxxxxxxx` / `+91...`), `redis://`/`rediss://` URL credentials, or `Bearer ...` tokens even if placed in allowlisted fields.
- Phone numbers, caller identities, applicant names/notes, transcripts, JWT secrets, and Redis credentials are never published onto Redis Pub/Sub or SSE streams, and are never logged. Error logs and `get_health_status()` mask Redis credentials via `_redact_redis_url()`.

---

## 6. Reconnect, Outage Degradation & Observability

- **Reconnect Loop:** Disconnects / socket errors trigger `_close_async_resources(pubsub, client)` before sleeping with bounded exponential backoff (`0.25s` base to `10.0s` max). Reconnects create a single fresh client + single subscription (zero duplicate subscriptions).
- **Outage & Auth Failures:** `RedisError` / `AuthenticationError` never rolls back a committed SQLite transaction or breaks REST booking endpoints; Redis Pub/Sub does not queue missed events across outages, so the existing 12-second frontend polling fallback (`PassBookingsPage.jsx`) reconciles state until Pub/Sub recovers.
- **Prometheus Metrics (`backend/app/core/metrics.py` & `/metrics`):**
  - `citylinc_booking_events_published_total`
  - `citylinc_booking_events_received_total`
  - `citylinc_booking_event_publish_failures_total`
  - `citylinc_booking_subscriber_reconnects_total`
  - `citylinc_booking_sse_delivery_failures_total`
  All metrics are unlabelled counters (zero high-cardinality labels and zero PII).
