"""
Exotel Voicebot Production Security & Compatibility Verification Suite.

Covers:
1. HTTP Basic Auth (valid, invalid, malformed, missing) on HTTPS Dynamic Resolver & WSS.
2. Existing Bearer / Token / Custom Header compatibility & production query-token scoping.
3. Trusted-proxy-aware EXOTEL_ALLOWED_IPS & X-Forwarded-For spoof rejection.
4. Dedicated EXOTEL_WSS_TICKET_SECRET, call-bound expiry, signature validation, CallSid binding,
   and cross-worker single-use replay protection (local + mocked Redis).
5. Pre-accept WebSocket rejection (verifying WebSocket.accept() is never called on reject).
6. Dynamic HTTPS resolver HTTP 200 JSON contract (`{"url": "wss://..."}`), <= 3 params, <= 256 chars.
7. Caller PII and secret redaction in generated URLs, logs, and PIISanitizingFilter.
8. End-to-end mocked Exotel Connected -> Start -> Media -> Stop event flow.
"""
from __future__ import annotations

import base64
import logging
import os
import subprocess
import sys
import time
import urllib.parse
from typing import Dict
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from backend.app.api import voicelink_routes
from backend.app.core.config import ROOT_DIR, settings, validate_trusted_proxy_config
from backend.app.core.logging import PIISanitizingFilter
from backend.app.main import app


def _basic_header(username: str, password: str) -> Dict[str, str]:
    raw = f"{username}:{password}".encode("utf-8")
    return {"Authorization": f"Basic {base64.b64encode(raw).decode('ascii')}"}


class _SharedMockRedis:
    """Thread-safe mock Redis implementing atomic SET NX EX for multi-worker tests."""

    def __init__(self) -> None:
        self.seen_keys: Dict[str, tuple[str, int | None]] = {}
        self.set_calls: list[tuple[str, bool, int | None]] = []

    def set(self, key, value, nx=False, ex=None):
        self.set_calls.append((key, nx, ex))
        if nx and key in self.seen_keys:
            return False
        self.seen_keys[key] = (value, ex)
        return True


@pytest.fixture
def isolated_prod_exotel_env(monkeypatch):
    """Configures production-like Exotel security settings cleanly per test."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "WEBHOOK_AUTH_REQUIRED", True)
    monkeypatch.setattr(settings, "WEBHOOK_QUERY_TOKEN_ENABLED", False)
    monkeypatch.setattr(settings, "VOICELINK_AUTH_TOKEN", "ProdVoiceLinkToken_9a8b7c6d5e4f3210")
    monkeypatch.setattr(settings, "TELEPHONY_AUTH_TOKEN", "")
    monkeypatch.setattr(settings, "EXOTEL_VOICEBOT_BASIC_USER", "exotel_bot_user")
    monkeypatch.setattr(settings, "EXOTEL_VOICEBOT_BASIC_PASS", "ExotelBasicPass_9a8b7c6d5e4f3210")
    monkeypatch.setattr(settings, "EXOTEL_WSS_TICKET_SECRET", "DedicatedTicketSecret_9a8b7c6d5e4f")
    monkeypatch.setattr(settings, "EXOTEL_WS_TICKET_TTL_SECONDS", 120)
    monkeypatch.setattr(settings, "EXOTEL_ALLOWED_IPS", [])
    monkeypatch.setattr(settings, "ADMIN_TRUSTED_PROXY_IPS", [])
    with voicelink_routes._WS_TICKET_NONCE_LOCK:
        voicelink_routes._WS_TICKET_NONCES.clear()
    return settings


class TestResolverAndBasicAuthentication:
    def test_resolver_http_200_contract_basic_bearer_and_rejections(self, isolated_prod_exotel_env):
        client = TestClient(app)
        s = isolated_prod_exotel_env
        call_sid = "exo_sid_contract_001"
        raw_phone = "+919822012345"

        # Missing credentials -> 401
        r_missing = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}&CallFrom={urllib.parse.quote(raw_phone)}"
        )
        assert r_missing.status_code == 401

        # Invalid Basic password -> 401
        r_bad_pass = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}&CallFrom={urllib.parse.quote(raw_phone)}",
            headers=_basic_header(s.EXOTEL_VOICEBOT_BASIC_USER, "wrong_password"),
        )
        assert r_bad_pass.status_code == 401

        # Invalid Basic username -> 401
        r_bad_user = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}&CallFrom={urllib.parse.quote(raw_phone)}",
            headers=_basic_header("wrong_user", s.EXOTEL_VOICEBOT_BASIC_PASS),
        )
        assert r_bad_user.status_code == 401

        # Malformed Basic header -> 401
        r_malformed = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}",
            headers={"Authorization": "Basic !!!not_base64!!!"},
        )
        assert r_malformed.status_code == 401

        # Permanent token in query string rejected in production -> 401
        r_query_perm = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}&token={s.VOICELINK_AUTH_TOKEN}"
        )
        assert r_query_perm.status_code == 401

        # Valid Basic Auth -> HTTP 200 JSON {"url": "wss://..."}
        r_basic_ok = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}&CallFrom={urllib.parse.quote(raw_phone)}",
            headers={**_basic_header(s.EXOTEL_VOICEBOT_BASIC_USER, s.EXOTEL_VOICEBOT_BASIC_PASS), "X-Forwarded-Host": "callingagent.sarafoodsnsk.com"},
        )
        assert r_basic_ok.status_code == 200
        assert r_basic_ok.headers["content-type"].startswith("application/json")
        body = r_basic_ok.json()
        assert body["status"] == "allowed"
        assert body["call_id"] == call_sid
        assert body["url"].startswith("wss://callingagent.sarafoodsnsk.com/api/telephony/exotel/stream?")

        # Max 3 query params & <= 256 chars URL length enforced
        parsed = urllib.parse.urlsplit(body["url"])
        q_params = urllib.parse.parse_qs(parsed.query)
        assert len(q_params) <= 3
        assert set(q_params.keys()) == {"call_sid", "exp", "sig"}
        assert len(body["url"]) <= 256

        # No raw caller PII or permanent secrets in generated WSS URL
        assert "9822012345" not in body["url"]
        assert "caller=" not in body["url"]
        assert s.VOICELINK_AUTH_TOKEN not in body["url"]
        assert s.EXOTEL_VOICEBOT_BASIC_PASS not in body["url"]
        assert s.EXOTEL_WSS_TICKET_SECRET not in body["url"]

        # Existing Bearer & custom header compatibility preserved on HTTP webhooks/resolver
        r_bearer = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}_bearer",
            headers={"Authorization": f"Bearer {s.VOICELINK_AUTH_TOKEN}", "X-Forwarded-Host": "callingagent.sarafoodsnsk.com"},
        )
        assert r_bearer.status_code == 200
        r_custom = client.post(
            "/api/telephony/exotel/incoming",
            json={"CallSid": f"{call_sid}_incoming", "CallFrom": raw_phone},
            headers={"X-VoiceLink-Token": s.VOICELINK_AUTH_TOKEN},
        )
        assert r_custom.status_code == 200

    def test_resolver_requires_real_callsid_and_scopes_query_tokens(self, isolated_prod_exotel_env, monkeypatch):
        client = TestClient(app)
        s = isolated_prod_exotel_env

        # Missing CallSid on dynamic resolver -> 400 (no silent synthetic vl_* ID)
        r_no_sid = client.get(
            "/api/telephony/exotel/stream",
            headers=_basic_header(s.EXOTEL_VOICEBOT_BASIC_USER, s.EXOTEL_VOICEBOT_BASIC_PASS),
        )
        assert r_no_sid.status_code == 400
        assert "CallSid" in r_no_sid.json()["detail"]

        # Scoped legacy HTTP query-token compatibility when explicitly enabled for HTTP webhooks only
        monkeypatch.setattr(settings, "WEBHOOK_QUERY_TOKEN_ENABLED", True)
        r_http_legacy = client.post(
            f"/api/telephony/exotel/incoming?token={s.VOICELINK_AUTH_TOKEN}",
            json={"CallSid": "legacy_http_001", "CallFrom": "+919822012346"},
        )
        assert r_http_legacy.status_code == 200

        # WS endpoint STILL rejects permanent ?token= even when WEBHOOK_QUERY_TOKEN_ENABLED=True
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"/api/telephony/exotel/stream?token={s.VOICELINK_AUTH_TOKEN}"):
                pass


class TestTrustedIPAllowlistingAndProxySpoofing:
    def test_exotel_ip_allowlist_honors_trusted_proxy_and_blocks_spoofed_xff(self, isolated_prod_exotel_env, monkeypatch):
        client = TestClient(app)
        monkeypatch.setattr(settings, "EXOTEL_ALLOWED_IPS", ["182.76.143.0/24"])

        # Untrusted peer ("testclient") spoofing X-Forwarded-For MUST be rejected (401 HTTP, pre-accept WS)
        monkeypatch.setattr(settings, "ADMIN_TRUSTED_PROXY_IPS", [])
        r_spoof = client.get(
            "/api/telephony/exotel/stream?CallSid=exo_ip_spoof_1",
            headers={"X-Forwarded-For": "182.76.143.42"},
        )
        assert r_spoof.status_code == 401

        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/api/telephony/exotel/stream?call_sid=exo_ip_spoof_ws",
                headers={"X-Forwarded-For": "182.76.143.42"},
            ):
                pass

        # Trusted proxy ("testclient") forwarding real Exotel IP passes HTTP & WS
        monkeypatch.setattr(settings, "ADMIN_TRUSTED_PROXY_IPS", ["testclient"])
        r_ok = client.get(
            "/api/telephony/exotel/stream?CallSid=exo_ip_ok_1",
            headers={"X-Forwarded-For": "203.0.113.9, 182.76.143.42", "X-Forwarded-Host": "callingagent.sarafoodsnsk.com"},
        )
        assert r_ok.status_code == 200

        with patch("backend.app.api.voicelink_routes.tts_client.synthesize", return_value={"audio_base64": ""}):
            with client.websocket_connect(
                "/api/telephony/exotel/stream?call_sid=exo_ip_ok_ws",
                headers={"X-Forwarded-For": "182.76.143.42"},
            ) as ws:
                ws.send_json({"event": "stop", "stream_sid": "stream_ip_ok"})

        # Non-allowlisted real client behind trusted proxy is rejected
        r_non_exotel = client.get(
            "/api/telephony/exotel/stream?CallSid=exo_ip_bad_1",
            headers={"X-Forwarded-For": "198.51.100.77"},
        )
        assert r_non_exotel.status_code == 401

    def test_wildcard_exotel_allowed_ips_rejected_fail_closed(self):
        for bad_cidr in ("*", "0.0.0.0/0", "::/0", "not-an-ip"):
            with pytest.raises(ValueError, match="EXOTEL_ALLOWED_IPS"):
                validate_trusted_proxy_config(["127.0.0.1"], "127.0.0.1", [bad_cidr])


class TestWebSocketPreAcceptAuthAndTickets:
    def test_websocket_rejects_unauthenticated_and_invalid_before_accept(self, isolated_prod_exotel_env, monkeypatch):
        client = TestClient(app)
        s = isolated_prod_exotel_env
        accept_calls = 0
        orig_accept = WebSocket.accept

        async def _spy_accept(self, *args, **kwargs):
            nonlocal accept_calls
            accept_calls += 1
            return await orig_accept(self, *args, **kwargs)

        monkeypatch.setattr(WebSocket, "accept", _spy_accept)

        # 1. Missing credentials
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/telephony/exotel/stream?call_sid=ws_noauth"):
                pass

        # 2. Wrong Basic credentials
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/api/telephony/exotel/stream?call_sid=ws_badbasic",
                headers=_basic_header(s.EXOTEL_VOICEBOT_BASIC_USER, "wrong_secret"),
            ):
                pass

        # 3. Wrong Bearer token
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/api/telephony/exotel/stream?call_sid=ws_badbearer",
                headers={"Authorization": "Bearer wrong_bearer_token"},
            ):
                pass

        assert accept_calls == 0

    def test_wss_ticket_signature_expiry_callsid_mismatch_and_cross_worker_replay(
        self, isolated_prod_exotel_env, monkeypatch
    ):
        client = TestClient(app)
        s = isolated_prod_exotel_env
        call_sid = "exo_ticket_call_001"
        raw_phone = "+919822055566"

        res = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}&CallFrom={urllib.parse.quote(raw_phone)}",
            headers={**_basic_header(s.EXOTEL_VOICEBOT_BASIC_USER, s.EXOTEL_VOICEBOT_BASIC_PASS), "X-Forwarded-Host": "callingagent.sarafoodsnsk.com"},
        )
        assert res.status_code == 200
        parsed = urllib.parse.urlsplit(res.json()["url"])
        ws_path = f"{parsed.path}?{parsed.query}"

        # 1. Tampered signature rejected before accept
        qs = urllib.parse.parse_qs(parsed.query)
        tampered_sig = qs["sig"][0][:-4] + "dead"
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"{parsed.path}?call_sid={call_sid}&exp={qs['exp'][0]}&sig={tampered_sig}"):
                pass

        # 2. CallSid mismatch in query string rejected before accept
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"{parsed.path}?call_sid=other_call&exp={qs['exp'][0]}&sig={qs['sig'][0]}"):
                pass

        # 3. Expired ticket rejected before accept
        with patch("backend.app.api.voicelink_routes.time.time", return_value=int(qs["exp"][0]) + 10):
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(ws_path):
                    pass

        # 4. Cross-worker Redis single-use replay guard: first succeeds, second (replay) fails
        mock_redis = _SharedMockRedis()
        monkeypatch.setattr(voicelink_routes, "_get_replay_redis_client", lambda: mock_redis)

        with patch("backend.app.api.voicelink_routes.tts_client.synthesize", return_value={"audio_base64": ""}):
            # First connection with valid ticket succeeds
            with client.websocket_connect(ws_path) as ws:
                # Start event with mismatched call_sid must close 1008 without running greeting
                ws.send_json({
                    "event": "start",
                    "stream_sid": "strm_mismatch",
                    "start": {"stream_sid": "strm_mismatch", "call_sid": "forged_call_sid"},
                })
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    ws.receive_json()
                assert exc_info.value.code == 1008

        # Replayed exact same ticket across another worker MUST be rejected before accept
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(ws_path):
                pass
        assert len(mock_redis.seen_keys) == 1


class TestProtocolFlowAndLogRedaction:
    def test_valid_exotel_connected_start_media_stop_flow_and_log_hygiene(
        self, isolated_prod_exotel_env, monkeypatch, caplog
    ):
        client = TestClient(app)
        s = isolated_prod_exotel_env
        caplog.set_level(logging.INFO)
        mock_redis = _SharedMockRedis()
        monkeypatch.setattr(voicelink_routes, "_get_replay_redis_client", lambda: mock_redis)

        call_sid = "exo_flow_call_999"
        stream_sid = "exo_stream_999"
        raw_phone = "+919822077788"

        # 1. Dynamic HTTPS resolver authenticated via Basic Auth
        basic_hdrs = _basic_header(s.EXOTEL_VOICEBOT_BASIC_USER, s.EXOTEL_VOICEBOT_BASIC_PASS)
        r_res = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}&CallFrom={urllib.parse.quote(raw_phone)}",
            headers={**basic_hdrs, "X-Forwarded-Host": "callingagent.sarafoodsnsk.com"},
        )
        assert r_res.status_code == 200
        wss_url = r_res.json()["url"]
        parsed = urllib.parse.urlsplit(wss_url)
        ws_path = f"{parsed.path}?{parsed.query}"

        # 2. Connect WS using dynamic single-use ticket and execute full Exotel protocol flow
        silent_pcma = base64.b64encode(b"\xD5" * 320).decode("ascii")
        with patch("backend.app.api.voicelink_routes.tts_client.synthesize", return_value={"audio_base64": ""}):
            with client.websocket_connect(ws_path) as ws:
                ws.send_json({"event": "connected"})
                ws.send_json({
                    "event": "start",
                    "stream_sid": stream_sid,
                    "start": {
                        "stream_sid": stream_sid,
                        "call_sid": call_sid,
                        "from": raw_phone,
                        "media_format": {"encoding": "audio/x-alaw", "sample_rate": 8000},
                    },
                })
                greeting_evt = ws.receive_json()
                assert greeting_evt["event"] == "media"
                assert greeting_evt["stream_sid"] == stream_sid
                assert len(greeting_evt["media"]["payload"]) > 10

                ws.send_json({
                    "event": "media",
                    "stream_sid": stream_sid,
                    "media": {"payload": silent_pcma},
                })
                ws.send_json({"event": "stop", "stream_sid": stream_sid})

        # 3. Also verify direct WSS Basic Auth connection works cleanly
        with patch("backend.app.api.voicelink_routes.tts_client.synthesize", return_value={"audio_base64": ""}):
            with client.websocket_connect(
                f"/api/telephony/exotel/stream?call_sid={call_sid}_basic",
                headers=basic_hdrs,
            ) as ws_basic:
                ws_basic.send_json({"event": "connected"})
                ws_basic.send_json({
                    "event": "start",
                    "stream_sid": f"{stream_sid}_b",
                    "start": {
                        "stream_sid": f"{stream_sid}_b",
                        "call_sid": f"{call_sid}_basic",
                        "from": raw_phone,
                        "media_format": {"encoding": "audio/x-alaw", "sample_rate": 8000},
                    },
                })
                ev_b = ws_basic.receive_json()
                assert ev_b["event"] == "media"
                ws_basic.send_json({"event": "stop", "stream_sid": f"{stream_sid}_b"})

        # 4. Assert zero secret, signature, full-URL, or raw phone leakage in application logs
        app_logs = "\n".join(
            rec.getMessage()
            for rec in caplog.records
            if not rec.name.startswith("httpx")
        )
        assert call_sid in app_logs
        assert wss_url not in app_logs
        assert raw_phone not in app_logs
        assert "9822077788" not in app_logs
        assert s.EXOTEL_VOICEBOT_BASIC_PASS not in app_logs
        assert s.VOICELINK_AUTH_TOKEN not in app_logs
        assert s.EXOTEL_WSS_TICKET_SECRET not in app_logs
        assert basic_hdrs["Authorization"] not in app_logs

    def test_pii_sanitizing_filter_redacts_basic_sig_and_caller_query(self):
        filt = PIISanitizingFilter()
        rec = logging.LogRecord(
            name="citylinc.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="Authorization: Basic dXNlcjpzZWNyZXRwYXNz sig=abcdef012345.0123456789abcdef01234567 caller=+919822012345",
            args=(),
            exc_info=None,
        )
        assert filt.filter(rec) is True
        assert "dXNlcjpzZWNyZXRwYXNz" not in rec.msg
        assert "0123456789abcdef01234567" not in rec.msg
        assert "9822012345" not in rec.msg

    def test_url_builder_enforces_256_char_limit(self, isolated_prod_exotel_env):
        # Excessively long host causes fail-closed ValueError rather than silently exceeding 256 chars
        with pytest.raises(ValueError, match="256-character"):
            voicelink_routes._build_exotel_stream_url("a" * 220 + ".example.com", "call_sid_12345")

    def test_production_startup_rejects_weak_wss_ticket_secret_and_wildcard_exotel_ips(self):
        env_bad = os.environ.copy()
        env_bad["CITYLINC_SKIP_DOTENV"] = "true"
        env_bad["ENVIRONMENT"] = "production"
        env_bad["SESSION_STORE_BACKEND"] = "redis"
        env_bad["REDIS_URL"] = "redis://:SafeHexRedisPass123456@127.0.0.1:6379/0"
        env_bad["POLICY_ADMIN_API_KEY"] = "PolicyAdminKey_9a8b7c6d5e4f3210"
        env_bad["ADMIN_JWT_SECRET"] = "9a8b7c6d5e4f3210fedcba9876543210_JwtK9xQ"
        env_bad["VOICELINK_AUTH_TOKEN"] = "ProdVoiceLinkToken_9a8b7c6d5e4f3210"
        env_bad["ALLOWED_ORIGINS"] = "https://callingagent.sarafoodsnsk.com"
        env_bad["ALLOWED_HOSTS"] = "callingagent.sarafoodsnsk.com,127.0.0.1"
        env_bad["EXOTEL_WSS_TICKET_SECRET"] = "short"

        proc = subprocess.run(
            [sys.executable, "-c", "import backend.app.main"],
            cwd=str(ROOT_DIR),
            env=env_bad,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode != 0
        assert "EXOTEL_WSS_TICKET_SECRET" in (proc.stdout + proc.stderr)


class TestProductionReplayFailClosed:
    """Final P0 Security Gate tests: multi-worker Redis SET NX EX & outage fail-closed."""

    def test_production_wss_ticket_fails_closed_when_redis_unavailable(
        self, isolated_prod_exotel_env, monkeypatch
    ):
        client = TestClient(app)
        s = isolated_prod_exotel_env
        monkeypatch.setattr(voicelink_routes, "_get_replay_redis_client", lambda: None)

        accept_calls = 0
        orig_accept = WebSocket.accept

        async def _spy_accept(self, *args, **kwargs):
            nonlocal accept_calls
            accept_calls += 1
            return await orig_accept(self, *args, **kwargs)

        monkeypatch.setattr(WebSocket, "accept", _spy_accept)

        call_sid = "exo_p0_no_redis_001"
        res = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}",
            headers={
                **_basic_header(s.EXOTEL_VOICEBOT_BASIC_USER, s.EXOTEL_VOICEBOT_BASIC_PASS),
                "X-Forwarded-Host": "callingagent.sarafoodsnsk.com",
            },
        )
        assert res.status_code == 200
        parsed = urllib.parse.urlsplit(res.json()["url"])
        ws_path = f"{parsed.path}?{parsed.query}"
        qs = urllib.parse.parse_qs(parsed.query)

        # Simulated Worker A and Worker B must BOTH fail closed before accept when Redis is unavailable
        for backend_mode in ("redis", "memory"):
            monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", backend_mode)
            with voicelink_routes._WS_TICKET_NONCE_LOCK:
                voicelink_routes._WS_TICKET_NONCES.clear()

            assert (
                voicelink_routes._verify_and_consume_ws_ticket(call_sid, qs["exp"][0], qs["sig"][0])
                is False
            )
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(ws_path):
                    pass

            with voicelink_routes._WS_TICKET_NONCE_LOCK:
                assert len(voicelink_routes._WS_TICKET_NONCES) == 0

        assert accept_calls == 0

    def test_production_wss_ticket_fails_closed_across_workers_when_redis_errors(
        self, isolated_prod_exotel_env, monkeypatch
    ):
        client = TestClient(app)
        s = isolated_prod_exotel_env

        class _FailingRedis:
            def set(self, key, value, nx=False, ex=None):
                raise ConnectionError("Simulated Redis outage")

        monkeypatch.setattr(voicelink_routes, "_get_replay_redis_client", lambda: _FailingRedis())

        accept_calls = 0
        orig_accept = WebSocket.accept

        async def _spy_accept(self, *args, **kwargs):
            nonlocal accept_calls
            accept_calls += 1
            return await orig_accept(self, *args, **kwargs)

        monkeypatch.setattr(WebSocket, "accept", _spy_accept)

        call_sid = "exo_p0_redis_err_002"
        res = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}",
            headers={
                **_basic_header(s.EXOTEL_VOICEBOT_BASIC_USER, s.EXOTEL_VOICEBOT_BASIC_PASS),
                "X-Forwarded-Host": "callingagent.sarafoodsnsk.com",
            },
        )
        assert res.status_code == 200
        parsed = urllib.parse.urlsplit(res.json()["url"])
        ws_path = f"{parsed.path}?{parsed.query}"
        qs = urllib.parse.parse_qs(parsed.query)

        # Even if SESSION_STORE_BACKEND varies, production must NEVER fall back to local memory on Redis errors
        for worker_name, backend_mode in (("worker_a", "redis"), ("worker_b", "memory")):
            monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", backend_mode)
            with voicelink_routes._WS_TICKET_NONCE_LOCK:
                voicelink_routes._WS_TICKET_NONCES.clear()

            assert (
                voicelink_routes._verify_and_consume_ws_ticket(call_sid, qs["exp"][0], qs["sig"][0])
                is False
            ), f"{worker_name} must fail closed on Redis exception"

            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(ws_path):
                    pass

            with voicelink_routes._WS_TICKET_NONCE_LOCK:
                assert len(voicelink_routes._WS_TICKET_NONCES) == 0

        assert accept_calls == 0

    def test_multi_worker_shared_redis_atomic_single_use_and_expiry(
        self, isolated_prod_exotel_env, monkeypatch
    ):
        client = TestClient(app)
        s = isolated_prod_exotel_env
        shared_redis = _SharedMockRedis()
        monkeypatch.setattr(voicelink_routes, "_get_replay_redis_client", lambda: shared_redis)

        call_sid = "exo_p0_multiworker_003"
        res = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}",
            headers={
                **_basic_header(s.EXOTEL_VOICEBOT_BASIC_USER, s.EXOTEL_VOICEBOT_BASIC_PASS),
                "X-Forwarded-Host": "callingagent.sarafoodsnsk.com",
            },
        )
        assert res.status_code == 200
        parsed = urllib.parse.urlsplit(res.json()["url"])
        ws_path = f"{parsed.path}?{parsed.query}"

        # Worker A consumes ticket via WebSocket handshake + atomic Redis SET NX EX
        with patch("backend.app.api.voicelink_routes.tts_client.synthesize", return_value={"audio_base64": ""}):
            with client.websocket_connect(ws_path) as ws:
                ws.send_json({"event": "connected"})
                ws.send_json({"event": "stop", "stream_sid": "strm_mw"})

        assert len(shared_redis.set_calls) == 1
        key, nx_flag, ex_ttl = shared_redis.set_calls[0]
        assert key.startswith("citylinc:exotel_ws_ticket:")
        assert nx_flag is True
        assert 1 <= ex_ttl <= s.EXOTEL_WS_TICKET_TTL_SECONDS + 31

        # Simulate Worker B (empty process-local cache) attempting to replay same ticket
        with voicelink_routes._WS_TICKET_NONCE_LOCK:
            voicelink_routes._WS_TICKET_NONCES.clear()

        accept_calls = 0
        orig_accept = WebSocket.accept

        async def _spy_accept(self, *args, **kwargs):
            nonlocal accept_calls
            accept_calls += 1
            return await orig_accept(self, *args, **kwargs)

        monkeypatch.setattr(WebSocket, "accept", _spy_accept)

        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(ws_path):
                pass
        assert accept_calls == 0

        # Expired second ticket is rejected before touching Redis SET NX EX
        res_exp = client.get(
            f"/api/telephony/exotel/stream?CallSid={call_sid}_exp",
            headers={
                **_basic_header(s.EXOTEL_VOICEBOT_BASIC_USER, s.EXOTEL_VOICEBOT_BASIC_PASS),
                "X-Forwarded-Host": "callingagent.sarafoodsnsk.com",
            },
        )
        assert res_exp.status_code == 200
        exp_parsed = urllib.parse.urlsplit(res_exp.json()["url"])
        exp_qs = urllib.parse.parse_qs(exp_parsed.query)
        prior_calls = len(shared_redis.set_calls)
        with patch("backend.app.api.voicelink_routes.time.time", return_value=int(exp_qs["exp"][0]) + 10):
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(f"{exp_parsed.path}?{exp_parsed.query}"):
                    pass
        assert accept_calls == 0
        assert len(shared_redis.set_calls) == prior_calls

    @pytest.mark.parametrize("env_name", ["development", "test"])
    def test_dev_and_test_env_retain_local_memory_fallback_when_redis_absent(
        self, isolated_prod_exotel_env, monkeypatch, env_name
    ):
        monkeypatch.setattr(settings, "ENVIRONMENT", env_name)
        monkeypatch.setattr(voicelink_routes, "_get_replay_redis_client", lambda: None)

        ticket = voicelink_routes._mint_exotel_ws_ticket("exo_dev_local_call")
        assert ticket is not None
        exp_str, sig_str = ticket

        # First consumption succeeds via local TTL map; replay fails; expired ticket fails
        assert voicelink_routes._verify_and_consume_ws_ticket("exo_dev_local_call", exp_str, sig_str) is True
        assert voicelink_routes._verify_and_consume_ws_ticket("exo_dev_local_call", exp_str, sig_str) is False

        with patch("backend.app.api.voicelink_routes.time.time", return_value=int(exp_str) + 5):
            assert voicelink_routes._verify_and_consume_ws_ticket("exo_dev_local_call", exp_str, sig_str) is False
