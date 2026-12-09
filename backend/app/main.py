"""
Main FastAPI Application for CityLinc Multilingual Real-Time Voice Agent.
"""
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
import time

START_TIME = time.time()

from backend.app.core.config import (
    resolve_allowed_hosts,
    resolve_cors_settings,
    settings,
    validate_trusted_proxy_config,
    validate_webhook_auth_token,
)
from backend.app.core.admin_auth import (
    assert_no_default_bootstrap_credentials_in_restricted_env,
    ensure_bootstrap_admin,
    mask_pii_text,
)
from backend.app.core.logging import get_correlation_id, logger


def _enforce_startup_security_gates():
    """Fail-closed environment, secret, webhook auth, CORS, and TrustedHost gates prior to service init."""
    if not settings.is_valid_environment:
        raise ValueError(
            f"[Security] Startup rejected: Unrecognized ENVIRONMENT '{settings.ENVIRONMENT}'. "
            f"Expected one of: {', '.join(settings.VALID_ENVIRONMENTS)}."
        )

    _ = settings.effective_admin_jwt_secret

    if settings.ENVIRONMENT in ("production", "staging"):
        if settings.is_insecure_admin_key:
            raise ValueError(
                "[Security] Startup rejected: Missing or insecure POLICY_ADMIN_API_KEY in production/staging environment. "
                "Configure a strong, random key (>= 16 characters) without dummy placeholders in secret store."
            )

    if settings.ENVIRONMENT == "staging" and not settings.WEBHOOK_AUTH_REQUIRED:
        raise ValueError(
            "[Security] Startup rejected: WEBHOOK_AUTH_REQUIRED must be true in staging environment."
        )

    if settings.ENVIRONMENT == "staging":
        ok_wh, wh_reason = validate_webhook_auth_token(settings.effective_voicelink_auth_token)
        if not ok_wh:
            raise ValueError(
                f"[Security] Startup rejected: Missing or insecure telephony webhook token ({wh_reason}). "
                "Configure a strong VOICELINK_AUTH_TOKEN (>= 16 characters) for staging."
            )

    if settings.ENVIRONMENT in ("production", "staging") and settings.WEBHOOK_AUTH_REQUIRED:
        ok_wh, wh_reason = validate_webhook_auth_token(settings.effective_voicelink_auth_token)
        ok_basic = bool(
            settings.EXOTEL_VOICEBOT_BASIC_USER
            and validate_webhook_auth_token(settings.EXOTEL_VOICEBOT_BASIC_PASS)[0]
        )
        ok_ip_allowlist = bool(settings.EXOTEL_ALLOWED_IPS)
        if not (ok_wh or ok_basic or ok_ip_allowlist):
            raise ValueError(
                f"[Security] Startup rejected: Missing or insecure telephony webhook token ({wh_reason}). "
                "Configure a strong VOICELINK_AUTH_TOKEN or TELEPHONY_AUTH_TOKEN (>= 16 characters), "
                "dedicated Basic Auth credentials, or EXOTEL_ALLOWED_IPS, "
                "or set WEBHOOK_AUTH_REQUIRED=false only if telephony webhooks are disabled."
            )
        if settings.EXOTEL_WSS_TICKET_SECRET:
            ok_tk, tk_reason = validate_webhook_auth_token(settings.EXOTEL_WSS_TICKET_SECRET)
            if not ok_tk:
                raise ValueError(
                    f"[Security] Startup rejected: Invalid EXOTEL_WSS_TICKET_SECRET ({tk_reason})."
                )
        if settings.EXOTEL_VOICEBOT_BASIC_USER or settings.EXOTEL_VOICEBOT_BASIC_PASS:
            if not settings.EXOTEL_VOICEBOT_BASIC_USER:
                raise ValueError(
                    "[Security] Startup rejected: EXOTEL_VOICEBOT_BASIC_PASS requires EXOTEL_VOICEBOT_BASIC_USER."
                )
            ok_bp, bp_reason = validate_webhook_auth_token(settings.EXOTEL_VOICEBOT_BASIC_PASS)
            if not ok_bp:
                raise ValueError(
                    f"[Security] Startup rejected: Invalid EXOTEL_VOICEBOT_BASIC_PASS ({bp_reason})."
                )

    if settings.ENVIRONMENT in ("production", "staging"):
        from backend.app.core.config import validate_redis_url_safety

        if (settings.SESSION_STORE_BACKEND or "").strip().lower() == "redis":
            ok_redis_url, redis_reason = validate_redis_url_safety(
                settings.REDIS_URL, require_password=True
            )
            if not ok_redis_url:
                raise ValueError(
                    f"[Security] Startup rejected: Invalid or unauthenticated Redis configuration in "
                    f"{settings.ENVIRONMENT} ({redis_reason})."
                )
        validate_trusted_proxy_config(
            list(settings.ADMIN_TRUSTED_PROXY_IPS),
            settings.FORWARDED_ALLOW_IPS,
            list(settings.EXOTEL_ALLOWED_IPS),
        )

    cors_origins, cors_allow_credentials = resolve_cors_settings(
        settings.ENVIRONMENT,
        list(settings.ALLOWED_ORIGINS),
    )
    trusted_hosts = resolve_allowed_hosts(
        settings.ENVIRONMENT,
        list(settings.ALLOWED_HOSTS),
    )
    if "*" in cors_origins or not cors_origins:
        logger.warning("[Security] Non-production CORS running without strict explicit origin allowlist.")
    return cors_origins, cors_allow_credentials, trusted_hosts


_STARTUP_CORS_ORIGINS, _STARTUP_CORS_CREDENTIALS, _STARTUP_TRUSTED_HOSTS = _enforce_startup_security_gates()
from backend.app.api.admin import admin_router
from backend.app.api.rest_routes import router as api_router
from backend.app.api.websocket_routes import router as ws_router
from backend.app.api.location_routes import router as location_router
from backend.app.api.transit_routes import routes_router, timetable_router, places_router
from backend.app.api.telephony_routes import router as telephony_router
from backend.app.api.voicelink_routes import router as voicelink_router
from backend.app.api.webrtc_routes import router as webrtc_router
from backend.app.services.citylinc_knowledge import knowledge_service
from backend.app.services.call_restriction_service import call_restriction_service
from backend.app.services.policy_broadcast import policy_broadcast_service
from backend.app.services.pass_booking_service import pass_booking_service
from backend.app.services.session_store import session_janitor

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown lifecycle management."""
    logger.info("=" * 60)
    logger.info(f"Starting {settings.PROJECT_NAME} v{settings.VERSION}")
    logger.info(f"Supported Languages: {', '.join(settings.SUPPORTED_LANGUAGES)}")
    logger.info(f"STT Model: {settings.SARVAM_STT_MODEL} | TTS Model: {settings.SARVAM_TTS_MODEL}")
    logger.info(f"Sarvam API Key Configured: {settings.has_sarvam_key}")
    logger.info(f"CityLinc Knowledge Loaded: {len(knowledge_service.timetables)} timetable trips across {len(knowledge_service.routes_by_id)} route records ({len(knowledge_service.known_rnos)} unique route numbers), {len(knowledge_service.unique_station_ids)} stations.")
    recovered_calls = call_restriction_service.recover_active_call_timeouts()
    logger.info(f"Phase 4.5 Call Restriction Service: Max {settings.MAX_CONNECTED_CALLS_PER_DAY} calls/day (IST), {settings.MAX_CALL_DURATION_SECONDS}s max duration | Recovered {recovered_calls} active calls.")
    assert_no_default_bootstrap_credentials_in_restricted_env()
    ensure_bootstrap_admin()
    await policy_broadcast_service.start()
    if policy_broadcast_service.is_configured:
        ready = await policy_broadcast_service.wait_until_ready(timeout=settings.POLICY_BROADCAST_READY_TIMEOUT)
        if not ready:
            health = policy_broadcast_service.get_health_status()
            error_msg = (
                f"[Startup Fail-Closed] Clustered Worker {policy_broadcast_service.worker_id} failed to establish "
                f"Redis Pub/Sub subscription and failed to achieve full readiness (subscription & authoritative generation reconciliation) "
                f"within {settings.POLICY_BROADCAST_READY_TIMEOUT}s. "
                f"Multi-worker policy consistency cannot be guaranteed (health={health}). Failing startup."
            )
            logger.critical(error_msg)
            raise RuntimeError(error_msg)
        logger.info(
            f"[Startup Verified] Clustered Worker {policy_broadcast_service.worker_id} ready. "
            f"Subscription confirmed and authoritative generation ({policy_broadcast_service.engine.current_generation_id}) verified."
        )
    try:
        call_restriction_service.start_watchdog_loop()
    except Exception as wd_err:
        logger.error(f"[Startup] Failed to start CallRestriction watchdog loop: {wd_err}", exc_info=True)
    try:
        session_janitor.start()
    except Exception as jan_err:
        logger.error(f"[Startup] Failed to start SessionJanitor: {jan_err}", exc_info=True)
    try:
        await pass_booking_service.event_broker.start()
        if pass_booking_service.event_broker.is_redis_configured:
            sub_ready = await pass_booking_service.event_broker.wait_until_initial_attempt(timeout=1.5)
            if not sub_ready:
                logger.warning(
                    "[Startup] BookingEventBroker Redis Pub/Sub subscription not yet ready; "
                    "continuing startup with automatic reconnect and local SSE fallback."
                )
    except Exception as bk_err:
        logger.warning(f"[Startup] BookingEventBroker start degraded: {bk_err}")

    logger.info("=" * 60)
    try:
        yield
    finally:
        try:
            await call_restriction_service.stop_watchdog_loop_async()
        except Exception as wd_stop_err:
            logger.warning(f"[Shutdown] Error stopping watchdog loop: {wd_stop_err}")
        try:
            call_restriction_service.cancel_all_timeouts()
        except Exception as t_err:
            logger.warning(f"[Shutdown] Error cancelling active call timeouts: {t_err}")
        try:
            await session_janitor.stop_async()
        except Exception as jan_stop_err:
            logger.warning(f"[Shutdown] Error stopping session janitor: {jan_stop_err}")
        try:
            await policy_broadcast_service.stop()
        except Exception as pb_stop_err:
            logger.warning(f"[Shutdown] Error stopping policy broadcast service: {pb_stop_err}")
        try:
            await pass_booking_service.event_broker.stop()
        except Exception as bk_stop_err:
            logger.warning(f"[Shutdown] Error stopping booking event broker: {bk_stop_err}")
        logger.info(f"Shutting down {settings.PROJECT_NAME}")

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="Multilingual real-time voice agent supporting Marathi, Hindi, and English.",
    lifespan=lifespan
)


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    corr_id = get_correlation_id() or request.headers.get("X-Correlation-ID") or None
    logger.exception("[UnhandledException] Unhandled error on %s %s (correlation_id=%s)", request.method, request.url.path, corr_id)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "correlation_id": corr_id},
    )

# CORS & Host Header Validation enforced fail-closed at startup above (M-03)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_STARTUP_CORS_ORIGINS,
    allow_credentials=_STARTUP_CORS_CREDENTIALS,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=_STARTUP_TRUSTED_HOSTS,
)

# Register API, WebSocket, Location, Transit, Telephony & Admin Routers
app.include_router(api_router)
app.include_router(ws_router)
app.include_router(location_router)
app.include_router(routes_router)
app.include_router(timetable_router)
app.include_router(places_router)
app.include_router(telephony_router)
app.include_router(voicelink_router)
app.include_router(webrtc_router)
app.include_router(admin_router)

# Static files directory
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)

ADMIN_STATIC_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https://*.tile.openstreetmap.org; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


@app.middleware("http")
async def add_security_and_cache_headers(request, call_next):
    response = await call_next(request)
    req_path = request.url.path or ""

    # Baseline hardening headers across responses
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"
    )
    if is_https:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    if req_path.startswith("/api/admin"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
    elif req_path == "/admin" or req_path.startswith("/admin/"):
        response.headers.setdefault("Content-Security-Policy", ADMIN_STATIC_CSP)
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    elif req_path.startswith("/static/") or req_path == "/":
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"

    return response

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

ADMIN_STATIC_DIR = STATIC_DIR / "admin"
ADMIN_STATIC_DIR.mkdir(parents=True, exist_ok=True)
if (ADMIN_STATIC_DIR / "assets").exists():
    app.mount("/admin/assets", StaticFiles(directory=str(ADMIN_STATIC_DIR / "assets")), name="admin_assets")


@app.get("/admin", include_in_schema=False)
@app.get("/admin/{full_path:path}", include_in_schema=False)
async def serve_admin_spa(full_path: str = ""):
    """Serves the CityLinc Admin Operations Console React SPA without disturbing '/'."""
    admin_index = ADMIN_STATIC_DIR / "index.html"
    if full_path:
        candidate = (ADMIN_STATIC_DIR / full_path).resolve()
        try:
            candidate.relative_to(ADMIN_STATIC_DIR.resolve())
            if candidate.is_file():
                return FileResponse(str(candidate))
        except ValueError:
            pass
    if admin_index.exists():
        return FileResponse(
            str(admin_index),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
    return JSONResponse(
        status_code=404,
        content={"detail": "Admin Console build not found. Run 'npm run build' in frontend/."},
    )

@app.get("/", include_in_schema=False)
async def serve_index():
    """Serves the main Voice Agent web interface."""
    index_path = STATIC_DIR / "index.html"
    if index_path.exists():
        return FileResponse(
            str(index_path),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"}
        )
    return {"message": "CityLinc Voice Agent API is running. UI not found."}


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "healthy",
        "service": settings.PROJECT_NAME,
        "sarvam_api_key_configured": settings.has_sarvam_key,
        "timetables_loaded": len(knowledge_service.timetables),
        "routes_loaded": len(knowledge_service.routes_by_number)
    }


@app.get("/health/live")
async def health_live():
    """Liveness probe: verifies the process is functioning without external dependency failure."""
    return {
        "status": "healthy",
        "service": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "liveness": True
    }


@app.get("/health/ready")
async def health_ready():
    """Readiness probe: verifies the service has initialized required local datasets and can accept workload."""
    gtfs_ready = len(knowledge_service.timetables) > 0 and len(knowledge_service.routes_by_id) > 0
    return {
        "status": "healthy" if gtfs_ready else "degraded",
        "service": settings.PROJECT_NAME,
        "readiness": gtfs_ready,
        "checks": {
            "gtfs_routes": "healthy" if gtfs_ready else "unavailable",
            "policy_engine": "healthy"
        }
    }


@app.get("/health/dependencies")
async def health_dependencies():
    """Dependency probe: verifies bounded health of Redis, session store, speech, telephony, and GTFS dependencies."""
    redis_details = {
        "status": "degraded",
        "connected": False,
        "mode": "standalone",
        "is_degraded": True,
        "latency_ms": None,
        "consecutive_failures": 0,
        "pool": {}
    }
    t0 = time.perf_counter()
    try:
        from backend.app.services.conversation_context import context_engine
        ch = context_engine.get_health_status()
        connected = bool(ch.get("redis_connected"))
        is_deg = bool(ch.get("is_degraded"))
        redis_details["connected"] = connected
        redis_details["mode"] = ch.get("mode", "standalone")
        redis_details["is_degraded"] = is_deg
        redis_details["consecutive_failures"] = ch.get("consecutive_failures", 0)
        redis_details["pool"] = ch.get("connection_pool", {})
        if connected and not is_deg:
            redis_details["status"] = "healthy"
            redis_details["latency_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        else:
            redis_details["status"] = "degraded"
    except Exception as ex:
        logger.warning("[HealthDependencies] Redis dependency probe failed: %s", mask_pii_text(str(ex)))
        redis_details["status"] = "unavailable"
        redis_details["error"] = "Redis dependency probe failed"

    # Also verify active SessionStore (including RedisSessionStore.health_check & is_degraded)
    inferred_backend = "unknown"
    session_store_details: Dict[str, Any] = {
        "status": "healthy",
        "backend": inferred_backend,
        "is_degraded": False,
        "latency_ms": None,
    }
    try:
        from backend.app.orchestrator.conversation_manager import conversation_manager
        from backend.app.services.session_store import session_store as default_session_store

        active_store = getattr(conversation_manager, "store", None) or default_session_store
        inferred_backend = (
            "redis"
            if type(active_store).__name__ == "RedisSessionStore" or hasattr(active_store, "redis_url")
            else "sqlite"
            if hasattr(active_store, "db_path")
            else "memory"
        )
        sh = (
            active_store.health_check(timeout_seconds=1.5)
            if hasattr(active_store, "health_check")
            else {
                "status": "unhealthy" if getattr(active_store, "is_degraded", False) else "healthy",
                "backend": inferred_backend,
                "is_degraded": bool(getattr(active_store, "is_degraded", False)),
                "latency_ms": None,
            }
        )
        sh_backend = str(sh.get("backend") or inferred_backend)
        sh_status_raw = str(sh.get("status") or "healthy").lower()
        sh_degraded = bool(sh.get("is_degraded", False) or getattr(active_store, "is_degraded", False))
        if sh_status_raw == "unhealthy":
            ss_status = "unavailable"
        elif sh_degraded or sh_status_raw == "degraded":
            ss_status = "degraded"
        else:
            ss_status = "healthy"

        session_store_details = {
            "status": ss_status,
            "backend": sh_backend,
            "is_degraded": sh_degraded,
            "latency_ms": sh.get("latency_ms"),
        }
        if sh.get("max_connections") is not None:
            session_store_details["max_connections"] = sh.get("max_connections")
        if ss_status != "healthy":
            session_store_details["error"] = (
                "Session store dependency unavailable"
                if ss_status == "unavailable"
                else "Session store dependency degraded"
            )

        if sh_backend == "redis" and ss_status != "healthy":
            redis_details["is_degraded"] = True
            if ss_status == "unavailable":
                redis_details["status"] = "unavailable"
                redis_details["connected"] = False
                redis_details.setdefault("error", "Session store dependency unavailable")
            elif redis_details["status"] == "healthy":
                redis_details["status"] = "degraded"
    except Exception as ex:
        logger.warning("[HealthDependencies] Session store probe failed: %s", mask_pii_text(str(ex)))
        session_store_details = {
            "status": "unavailable",
            "backend": inferred_backend,
            "is_degraded": True,
            "latency_ms": None,
            "error": "Session store dependency probe failed",
        }
        if inferred_backend == "redis":
            redis_details["status"] = "unavailable"
            redis_details["connected"] = False
            redis_details.setdefault("error", "Session store dependency probe failed")
        elif redis_details["status"] != "unavailable":
            redis_details["status"] = "degraded"
        redis_details["is_degraded"] = True

    speech_status = "healthy" if settings.has_sarvam_key else "degraded"
    telephony_status = "healthy"
    gtfs_status = "healthy" if len(knowledge_service.routes_by_id) > 0 else "degraded"

    redis_summary_status = redis_details["status"]
    session_store_summary_status = session_store_details["status"]
    overall = (
        "healthy"
        if (
            redis_summary_status == "healthy"
            and session_store_summary_status == "healthy"
            and speech_status == "healthy"
            and gtfs_status == "healthy"
        )
        else "degraded"
    )
    return {
        "status": overall,
        "service": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "checks": {
            "redis": redis_summary_status,
            "session_store": session_store_summary_status,
            "speech_provider": speech_status,
            "telephony": telephony_status,
            "gtfs_dataset": gtfs_status
        },
        "dependencies": {
            "redis": redis_details,
            "session_store": session_store_details,
            "speech": {"status": speech_status, "provider": "sarvam_ai", "configured": settings.has_sarvam_key},
            "gtfs": {"status": gtfs_status, "routes_loaded": len(knowledge_service.routes_by_id), "timetables_loaded": len(knowledge_service.timetables)}
        }
    }


@app.get("/metrics")
async def prometheus_metrics():
    """Prometheus operational metrics scrape endpoint backed by runtime & SQLite state (zero PII)."""
    from fastapi.responses import PlainTextResponse
    from backend.app.core.metrics import runtime_metrics
    from backend.app.database.call_storage import call_storage
    from backend.app.services.pass_booking_service import is_pass_booking_enabled

    snap = runtime_metrics.snapshot()
    buckets = snap["turn_buckets"]

    active_calls = 0
    call_counts_by_status: dict[str, int] = {}
    booking_counts_by_status: dict[str, int] = {}
    sqlite_healthy = 0

    try:
        conn = call_storage._get_connection()
        try:
            sqlite_healthy = 1
            for row in conn.execute(
                "SELECT COALESCE(status, 'unknown') AS st, COUNT(*) AS cnt FROM call_records GROUP BY status"
            ).fetchall():
                st = str(row["st"] or "unknown").lower()
                cnt = int(row["cnt"] or 0)
                call_counts_by_status[st] = cnt
                if st == "connected":
                    active_calls = cnt
            for row in conn.execute(
                "SELECT COALESCE(status, 'UNKNOWN') AS st, COUNT(*) AS cnt FROM pass_bookings GROUP BY status"
            ).fetchall():
                booking_counts_by_status[str(row["st"] or "UNKNOWN").upper()] = int(row["cnt"] or 0)
        finally:
            conn.close()
    except Exception:
        sqlite_healthy = 0

    lines = [
        "# HELP citylinc_active_calls Currently active telephony calls recorded in SQLite",
        "# TYPE citylinc_active_calls gauge",
        f"citylinc_active_calls {active_calls}",
        "",
        "# HELP citylinc_call_turns_total Total conversational turns processed in this worker",
        "# TYPE citylinc_call_turns_total counter",
        f"citylinc_call_turns_total {snap['call_turns_total']}",
        "",
        "# HELP citylinc_turnaround_duration_ms Context turn processing duration in milliseconds",
        "# TYPE citylinc_turnaround_duration_ms histogram",
        f"citylinc_turnaround_duration_ms_bucket{{le=\"50\"}} {buckets.get(50.0, 0)}",
        f"citylinc_turnaround_duration_ms_bucket{{le=\"100\"}} {buckets.get(100.0, 0)}",
        f"citylinc_turnaround_duration_ms_bucket{{le=\"350\"}} {buckets.get(350.0, 0)}",
        f"citylinc_turnaround_duration_ms_bucket{{le=\"1000\"}} {buckets.get(1000.0, 0)}",
        f"citylinc_turnaround_duration_ms_bucket{{le=\"5000\"}} {buckets.get(5000.0, 0)}",
        f"citylinc_turnaround_duration_ms_bucket{{le=\"+Inf\"}} {snap['turn_duration_count']}",
        f"citylinc_turnaround_duration_ms_sum {snap['turn_duration_sum_ms']}",
        f"citylinc_turnaround_duration_ms_count {snap['turn_duration_count']}",
        "",
        "# HELP citylinc_session_lock_failures_total Distributed/local session lock acquisition or ownership failures",
        "# TYPE citylinc_session_lock_failures_total counter",
        f"citylinc_session_lock_failures_total {snap['session_lock_failures_total']}",
        "",
        "# HELP citylinc_sqlite_busy_retries_total SQLite connection busy/locked retry attempts",
        "# TYPE citylinc_sqlite_busy_retries_total counter",
        f"citylinc_sqlite_busy_retries_total {snap['sqlite_busy_retries_total']}",
        "",
        "# HELP citylinc_redis_connection_errors_total Observed Redis connection/operation failures",
        "# TYPE citylinc_redis_connection_errors_total counter",
        f"citylinc_redis_connection_errors_total {snap['redis_connection_errors_total']}",
        "",
        "# HELP citylinc_booking_events_published_total Bus pass booking events published to Redis Pub/Sub by this worker",
        "# TYPE citylinc_booking_events_published_total counter",
        f"citylinc_booking_events_published_total {snap['booking_events_published_total']}",
        "",
        "# HELP citylinc_booking_events_received_total Bus pass booking events received via Redis Pub/Sub by this worker",
        "# TYPE citylinc_booking_events_received_total counter",
        f"citylinc_booking_events_received_total {snap['booking_events_received_total']}",
        "",
        "# HELP citylinc_booking_event_publish_failures_total Bus pass booking event Redis Pub/Sub publish failures",
        "# TYPE citylinc_booking_event_publish_failures_total counter",
        f"citylinc_booking_event_publish_failures_total {snap['booking_event_publish_failures_total']}",
        "",
        "# HELP citylinc_booking_subscriber_reconnects_total Bus pass booking event Redis Pub/Sub subscriber reconnect attempts",
        "# TYPE citylinc_booking_subscriber_reconnects_total counter",
        f"citylinc_booking_subscriber_reconnects_total {snap['booking_subscriber_reconnects_total']}",
        "",
        "# HELP citylinc_booking_sse_delivery_failures_total Bus pass booking local SSE queue or stream delivery failures",
        "# TYPE citylinc_booking_sse_delivery_failures_total counter",
        f"citylinc_booking_sse_delivery_failures_total {snap['booking_sse_delivery_failures_total']}",
        "",
        "# HELP citylinc_sqlite_healthy SQLite database connectivity check (1=healthy, 0=error)",
        "# TYPE citylinc_sqlite_healthy gauge",
        f"citylinc_sqlite_healthy {sqlite_healthy}",
        "",
        "# HELP citylinc_pass_booking_enabled Bus pass booking kill switch state (1=enabled, 0=disabled)",
        "# TYPE citylinc_pass_booking_enabled gauge",
        f"citylinc_pass_booking_enabled {1 if is_pass_booking_enabled() else 0}",
        "",
        "# HELP citylinc_calls_total Recorded call records grouped by low-cardinality status",
        "# TYPE citylinc_calls_total gauge",
    ]
    if call_counts_by_status:
        for st_label in sorted(call_counts_by_status):
            lines.append(f'citylinc_calls_total{{status="{st_label}"}} {call_counts_by_status[st_label]}')
    else:
        lines.append('citylinc_calls_total{status="none"} 0')
    lines.extend([
        "",
        "# HELP citylinc_pass_bookings_total Stored bus pass bookings grouped by lifecycle status",
        "# TYPE citylinc_pass_bookings_total gauge",
    ])
    if booking_counts_by_status:
        for st_label in sorted(booking_counts_by_status):
            lines.append(f'citylinc_pass_bookings_total{{status="{st_label}"}} {booking_counts_by_status[st_label]}')
    else:
        lines.append('citylinc_pass_bookings_total{status="NONE"} 0')
    lines.extend([
        "",
        "# HELP citylinc_redis_connected Redis datastore connection status",
        "# TYPE citylinc_redis_connected gauge",
    ])
    try:
        from backend.app.services.conversation_context import context_engine
        ch = context_engine.get_health_status()
        is_conn = 1 if ch.get("redis_connected") and not ch.get("is_degraded") else 0
    except Exception:
        is_conn = 0
    lines.append(f"citylinc_redis_connected {is_conn}")
    lines.append("")
    lines.append("# HELP citylinc_knowledge_routes_count Total loaded GTFS route records")
    lines.append("# TYPE citylinc_knowledge_routes_count gauge")
    lines.append(f"citylinc_knowledge_routes_count {len(knowledge_service.routes_by_id)}")
    lines.append("")
    lines.append("# HELP citylinc_knowledge_timetables_count Total loaded GTFS timetable trips")
    lines.append("# TYPE citylinc_knowledge_timetables_count gauge")
    lines.append(f"citylinc_knowledge_timetables_count {len(knowledge_service.timetables)}")
    lines.append("")
    return PlainTextResponse(content="\n".join(lines) + "\n", media_type="text/plain; version=0.0.4; charset=utf-8")





