"""
Phase H4 Observability & Telemetry Test Suite.
Author: Agent Auditor-2 (@auditor-2) - SRE & Security Auditor

Tests:
1. Distributed correlation ID tracing context (set_correlation_id / get_correlation_id / clear_correlation_id).
2. Dynamic correlation ID injection into structured log records.
3. Proactive PII sanitization: unmasked Indian telephone numbers automatically redacted in log records.
4. Token & API key secret sanitization in log outputs.
5. Redis connection pool and cluster degradation telemetry schema.
6. Telephony webhook and WebSocket correlation ID propagation in logs.
"""
import io
import logging
import pytest
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.core.logging import (
    set_correlation_id,
    get_correlation_id,
    clear_correlation_id,
    CorrelationIdFilter,
    PIISanitizingFilter
)
from backend.app.services.conversation_context import context_engine


def test_h4_correlation_id_context_management():
    """Verify set_correlation_id, get_correlation_id, and clear_correlation_id lifecycle."""
    clear_correlation_id()
    assert get_correlation_id() == ""

    test_cid = "call_test_corr_123456"
    set_correlation_id(test_cid)
    assert get_correlation_id() == test_cid

    clear_correlation_id()
    assert get_correlation_id() == ""


def test_h4_correlation_id_log_formatting():
    """Verify log record formatter outputs correlation ID when present."""
    log_capture = io.StringIO()
    test_logger = logging.getLogger("citylinc.test.corr")
    test_logger.setLevel(logging.INFO)
    test_logger.propagate = False

    handler = logging.StreamHandler(log_capture)
    handler.addFilter(CorrelationIdFilter())
    formatter = logging.Formatter("[%(levelname)s] %(correlation_id)s%(message)s")
    handler.setFormatter(formatter)
    test_logger.addHandler(handler)

    try:
        # Case A: With correlation ID
        set_correlation_id("vl_session_998877")
        test_logger.info("Processing caller turn")
        output_a = log_capture.getvalue()
        assert "[vl_session_998877]" in output_a
        assert "Processing caller turn" in output_a

        # Case B: After clear
        log_capture.truncate(0)
        log_capture.seek(0)
        clear_correlation_id()
        test_logger.info("Standalone un-correlated turn")
        output_b = log_capture.getvalue()
        assert "[vl_session_998877]" not in output_b
        assert "Standalone un-correlated turn" in output_b
    finally:
        test_logger.removeHandler(handler)
        clear_correlation_id()


def test_h4_proactive_pii_sanitization():
    """Verify PIISanitizingFilter automatically redacts unmasked mobile numbers."""
    log_capture = io.StringIO()
    test_logger = logging.getLogger("citylinc.test.pii")
    test_logger.setLevel(logging.INFO)
    test_logger.propagate = False

    handler = logging.StreamHandler(log_capture)
    handler.addFilter(PIISanitizingFilter())
    formatter = logging.Formatter("%(message)s")
    handler.setFormatter(formatter)
    test_logger.addHandler(handler)

    try:
        raw_phone = "+919822334455"
        test_logger.info(f"Incoming call received from {raw_phone} on carrier line")
        logged = log_capture.getvalue()

        # Must NOT contain raw 10 digits
        assert "9822334455" not in logged
        # Must be redacted to masked format
        assert "982XXXXX455" in logged or "XXXXX" in logged
    finally:
        test_logger.removeHandler(handler)


def test_h4_proactive_secret_sanitization():
    """Verify PIISanitizingFilter automatically redacts secret bearer tokens and API keys."""
    log_capture = io.StringIO()
    test_logger = logging.getLogger("citylinc.test.secret")
    test_logger.setLevel(logging.INFO)
    test_logger.propagate = False

    handler = logging.StreamHandler(log_capture)
    handler.addFilter(PIISanitizingFilter())
    formatter = logging.Formatter("%(message)s")
    handler.setFormatter(formatter)
    test_logger.addHandler(handler)

    try:
        secret_token = "secret_voicelink_production_auth_key_9988"
        test_logger.info(f"Carrier Authorization header: Bearer {secret_token}")
        logged = log_capture.getvalue()

        # Must NOT contain raw secret
        assert secret_token not in logged
        assert "***REDACTED_SECRET***" in logged
    finally:
        test_logger.removeHandler(handler)


def test_h4_redis_health_telemetry_reporting():
    """Verify context_engine.get_health_status() schema includes cluster degradation indicators."""
    health = context_engine.get_health_status()
    assert "mode" in health
    assert "redis_connected" in health
    assert "is_degraded" in health
    assert "connection_pool" in health

    pool_info = health["connection_pool"]
    assert "max_connections" in pool_info
    assert pool_info["max_connections"] == 50
    assert "is_degraded" in pool_info
    assert "consecutive_failures" in pool_info
    assert "current_backoff_seconds" in pool_info
    assert "total_operations" in pool_info

    assert "active_sessions_count" in health
    assert "cached_callers_count" in health


def test_h4_telephony_webhook_correlation_propagation(caplog):
    """Verify /api/telephony/exotel/incoming injects CallSid correlation ID into logs."""
    client = TestClient(app)
    call_sid = "test_corr_webhook_call_776655"
    with caplog.at_level(logging.INFO):
        res = client.post(
            "/api/telephony/exotel/incoming",
            json={"CallSid": call_sid, "From": "+919876543210"}
        )
    assert res.status_code == 200

    # Verify log messages captured by the system contain the CallSid correlation ID
    matched = [rec for rec in caplog.records if call_sid in rec.getMessage() or getattr(rec, "correlation_id", "") == f"[{call_sid}] "]
    assert len(matched) > 0
