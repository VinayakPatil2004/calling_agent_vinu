# Exotel Voicebot Production Security Remediation — Final Implementation & Test Report

**Status:** IMPLEMENTED & LOCALLY VERIFIED (Awaiting Separate Production Deployment Approval)  
**Target Endpoints:**
- HTTP Dynamic Resolver: `GET /api/telephony/exotel/stream` (and `POST/GET /api/telephony/exotel/incoming`)
- WebSocket Audio Bridge: `WSS /api/telephony/exotel/stream`
**Files Modified / Added (Workspace Only — `.env.production`, Apache, and Docker Prod Untouched):**
- `backend/app/core/config.py`
- `backend/app/core/logging.py`
- `backend/app/main.py`
- `backend/app/api/voicelink_routes.py`
- `tests/test_exotel_voicebot_security.py` (new)
- `tests/test_phase_h2_session_reliability.py` (updated stale raw-phone URL assertion)

---

## 1. Verified Exotel Voicebot Compatibility Findings

1. **Separate HTTPS Dynamic Resolver vs. WSS Authentication:**
   - **WSS Audio Endpoint (`wss://...`):** Exotel explicitly documents HTTP Basic Auth (`wss://<API_KEY>:<API_TOKEN>@domain/path` -> `Authorization: Basic <base64>`) and regional source IP whitelisting.
   - **HTTPS Dynamic Resolver (`GET https://.../api/telephony/exotel/stream`):** Exotel sends an `HTTP GET` with call parameters (`CallSid`, `CallFrom`, `CallTo`, `Direction`, `CurrentTime`) and expects `HTTP 200` `application/json` `{"url": "wss://..."}`. Exotel does **not** automatically carry HTTP `Authorization` headers across onto the dynamic `wss://` follow-up URL unless Basic credentials are embedded in the returned URL or the WSS endpoint validates IP allowlisting or a **short-lived, call-bound, single-use HMAC ticket**.
   - **Official Exotel Outbound IP Policy:** Exotel does **not** publish a single static global CIDR table in public documentation; Exotel explicitly instructs account holders to obtain their region-specific outbound IP ranges directly from **Exotel Support (`hello@exotel.com`)**. No synthetic or unverified CIDRs were hardcoded anywhere in this codebase.

---

## 2. Implemented Safeguards Summary

| Safeguard | Implementation Details | Location |
| :--- | :--- | :--- |
| **1. Separate HTTPS & WSS Auth Verifiers** | `_verify_voicelink_auth()` handles HTTP endpoints; `_verify_exotel_ws_auth()` handles WebSocket upgrades independently before acceptance. | `backend/app/api/voicelink_routes.py:415-488` |
| **2. Exotel Basic Auth Support** | `_verify_basic_auth_header()` safely decodes `Authorization: Basic <base64>` (`validate=True`) and checks both `EXOTEL_VOICEBOT_BASIC_USER` and `EXOTEL_VOICEBOT_BASIC_PASS` (or fallback token) via `hmac.compare_digest`. | `backend/app/api/voicelink_routes.py` (`_verify_basic_auth_header`) |
| **3. Trusted-Proxy IP Allowlisting** | `_is_exotel_ip_allowed()` uses `extract_client_ip()` so spoofed `X-Forwarded-For` headers from untrusted peers are ignored. Wildcards (`*`, `0.0.0.0/0`, `::/0`) and invalid CIDRs in `EXOTEL_ALLOWED_IPS` are rejected fail-closed at startup. | `backend/app/api/voicelink_routes.py` (`_is_exotel_ip_allowed`), `config.py`, `main.py` |
| **4. Dedicated `EXOTEL_WSS_TICKET_SECRET` & Fail-Closed Cross-Worker Replay Guard** | `_mint_exotel_ws_ticket()` signs `f"{call_sid}\|{exp}\|{nonce}"` (`EXOTEL_WS_TICKET_TTL_SECONDS`, bounded 30–300s, default 120s) using `EXOTEL_WSS_TICKET_SECRET`. `_record_ws_ticket_nonce_once()` atomically records single-use digests across workers via `redis_client.set(key, "1", nx=True, ex=bounded_ttl)`. **In `production` and `staging`, missing Redis client or Redis `SET` exceptions fail closed (`return False`) and never use `_WS_TICKET_NONCES`.** Process-local TTL fallback runs only in `development`/`test`. | `backend/app/api/voicelink_routes.py:292-386`, `config.py` |
| **5. `CallSid` Validation & Binding** | Dynamic resolver `GET /stream` returns HTTP `400` if `CallSid` is missing (no synthetic `vl_*`). Ticket-authenticated WS connections bind `CallSid` at handshake, validate `start.call_sid == ticket_call_sid`, and close (`1008`) on mismatch or missing `CallSid` in authenticated mode. | `backend/app/api/voicelink_routes.py` (`exotel_dynamic_resolver`, `voicelink_stream_ws`) |
| **6. Pre-Accept WebSocket Gate** | `_verify_exotel_ws_auth(websocket)` runs **before** `await websocket.accept()`; unauthorized, expired, replayed, or Redis-unavailable production handshakes close with `code=1008` prior to `accept()`. | `backend/app/api/voicelink_routes.py` (`voicelink_stream_ws`) |
| **7. Scoped Query-Token Policy & Carrier URL Limits** | Permanent `?token=` / `?api_key=` disabled by default in `production`/`staging` (`WEBHOOK_QUERY_TOKEN_ENABLED=false`) on HTTP webhooks while preserving opt-in legacy HTTP fallback if needed; **always rejected** on `WS /stream`. `_build_exotel_stream_url()` removes `caller`, enforces `<= 3` query params (`call_sid`, `exp`, `sig`), and enforces `<= 256` chars. | `backend/app/core/config.py`, `voicelink_routes.py:389-412` |
| **8. PII & Secret Log Redaction** | Dynamic handshake log records only `call_id` + masked caller (no full stream URL, no credentials). `PIISanitizingFilter` (`logging.py`) redacts `Basic <b64>`, `Bearer`, `sig=`, `%2B91` phones, and `caller=`/`phone=`/`from=` query strings without breaking `%s` log templates. | `backend/app/api/voicelink_routes.py`, `backend/app/core/logging.py:45-53` |

---

## 3. Automated Test Execution Report (Local Verification)

Command executed after final edits:
```powershell
python -m pytest tests/test_exotel_voicebot_security.py tests/test_voicelink_telephony_suite.py tests/test_phase12_preflight_and_webhook_security.py tests/test_phase1_p0_call_lifecycle.py tests/test_phase_h2_session_reliability.py tests/test_c03_voicelink_query_intel_security.py tests/test_phase3_resilience.py tests/test_phase4a_cross_worker_persistence.py tests/test_phase_i_speech_validation.py -v
```

| Suite | Result | Notes |
| :--- | :---: | :--- |
| `tests/test_exotel_voicebot_security.py` | **15 passed** | Basic Auth, Bearer/custom header, resolver `HTTP 200` JSON + `CallSid` requirement, scoped query-token policy, IP allowlist + XFF spoof resistance, pre-accept WS `accept()` spy (`0` calls), HMAC sig/expiry/`CallSid`, multi-worker shared Redis `SET NX EX` single-use consumption, **production/staging fail-closed on missing/failing Redis across workers**, dev/test local TTL fallback, <= 3 params & <= 256-char limit, PII/secret log redaction, `connected->start->media->stop` flow, startup gate |
| `tests/test_voicelink_telephony_suite.py` | **12 passed** | All existing telephony auth, normalization, PCMA/PCM16 codecs, daily limit, duplicate status idempotency, race safety, WS protocol, timeout/hangup tests |
| `tests/test_phase12_preflight_and_webhook_security.py` | **11 passed** | Webhook token validation, fail-closed startup, Apache/cPanel checks, Phase 15.2 proxy & Uvicorn tests |
| `tests/test_phase1_p0_call_lifecycle.py` | **10 passed** | Call lifecycle, pre-start WS disconnect, watchdog/recovery |
| `tests/test_phase_h2_session_reliability.py` | **6 passed** | Updated `test_h2_callsid_and_caller_propagation_json` to assert PII-free `stream_url` + Redis pre-warming |
| `tests/test_c03_voicelink_query_intel_security.py` | **6 passed** | Admin RBAC & audit security |
| `tests/test_phase3_resilience.py` | **7 passed** | Circuit breaker, audio cache, TTS fallback resilience |
| `tests/test_phase4a_cross_worker_persistence.py` | **11 passed** | Cross-worker Redis/SQLite session persistence |
| `tests/test_phase_i_speech_validation.py` | **6 passed** | Mocked E2E speech lifecycle & Marathi normalization |
| **Total Combined Run (`task-22622`)** | **84 passed, 0 failed, 0 skipped** (`33.52s`) | Zero failures, zero skipped assertions |

---

## 4. Production Configuration Instructions (No Real Secrets — Apply Only After Approval)

Do **not** commit `.env.production`. When ready to deploy after separate approval:

1. **Generate Strong Random Secrets (`openssl rand -hex 32`):**
   - `VOICELINK_AUTH_TOKEN=<strong_random_webhook_secret>`
   - `EXOTEL_WSS_TICKET_SECRET=<dedicated_random_ticket_secret>`
   - `EXOTEL_VOICEBOT_BASIC_USER=<non_default_basic_username>`
   - `EXOTEL_VOICEBOT_BASIC_PASS=<strong_random_basic_password>`
2. **Verify Regional Exotel IPs (Optional Defense-in-Depth):**
   - Request your account's official regional egress CIDRs from `hello@exotel.com`.
   - Set `EXOTEL_ALLOWED_IPS=<comma_separated_official_cidrs>` (never `*` or `0.0.0.0/0`), and ensure `ADMIN_TRUSTED_PROXY_IPS` includes `127.0.0.1` + the verified Docker bridge gateway `/32`.
3. **Production `.env.production` Security Flags:**
   - `WEBHOOK_AUTH_REQUIRED=true`
   - `WEBHOOK_QUERY_TOKEN_ENABLED=false` *(set `true` only temporarily if an existing non-Exotel HTTP webhook still passes `?token=`)*
   - `EXOTEL_WS_TICKET_TTL_SECONDS=120`
4. **Exotel Flow Builder -> Voicebot Applet Configuration:**
   - Dynamic HTTPS URL with Basic Auth:
     `https://<EXOTEL_VOICEBOT_BASIC_USER>:<EXOTEL_VOICEBOT_BASIC_PASS>@callingagent.sarafoodsnsk.com/api/telephony/exotel/stream`
   - Or, if using Exotel IP allowlisting (`EXOTEL_ALLOWED_IPS`) without credentials in the applet URL:
     `https://callingagent.sarafoodsnsk.com/api/telephony/exotel/stream`
   - In both modes, the resolver returns `{"url": "wss://callingagent.sarafoodsnsk.com/api/telephony/exotel/stream?call_sid=...&exp=...&sig=..."}` with zero caller phone PII and zero permanent secrets.
