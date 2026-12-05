"""
Phase R2 Backend Security, Rate-Limiting, Concurrency, Multi-Worker & RBAC Tests.
Verifies:
- R2.4: Per-IP, per-(account, IP), and bounded global per-account rate limiting
- R2.4: Progressive delay, generic error messages (anti-enumeration), audit log hygiene
- R2.4: Trusted reverse proxy X-Forwarded-For enforcement
- R2.4: Thread concurrency & multi-process SQLite WAL cross-worker atomicity
- R2.4: Redis atomic Lua path & Redis outage fallback / strict fail-closed 503
- R2.2: PATCH /api/admin/users/{id} validation, self-protection, RBAC, session revocation, audit logs
- R2.3: PATCH /api/admin/incidents/{id} severity/assignee validation, unassign, RBAC, timeline & audit
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import subprocess
import sys
import time
import uuid
from typing import Any, Dict, List

import pytest

from backend.app.core.config import settings
from backend.app.core.login_rate_limiter import AdminLoginRateLimiter
from backend.app.database.call_storage import call_storage


def _fake_login(api_client, username: str, password: str, headers: Dict[str, str] | None = None):
    return api_client.post(
        "/api/admin/auth/login",
        json={"username": username, "password": password},
        headers=headers or {},
    )


def test_r2_4_login_rate_limit_pair_lockout_and_cooldown_recovery(
    api_client, super_admin_session, monkeypatch
):
    """Repeated failed logins lock out (account, IP) temporarily and recover cleanly after cooldown."""
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_IP_MAX_ATTEMPTS", 5)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_LOCKOUT_SECONDS", 60)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_PROGRESSIVE_DELAY_ENABLED", False)

    fake_clock = [1_700_000_000.0]
    monkeypatch.setattr(time, "time", lambda: fake_clock[0])

    uname = super_admin_session["username"]
    good_pw = super_admin_session["password"]

    for i in range(5):
        r = _fake_login(api_client, uname, f"WrongPass#{i}")
        assert r.status_code == 401
        assert r.json()["detail"] == "Invalid username or password"

    # 6th attempt must be blocked before password check (even with right password!)
    blocked = _fake_login(api_client, uname, good_pw)
    assert blocked.status_code == 429
    assert int(blocked.headers.get("Retry-After", "0")) > 0
    assert blocked.json()["detail"] == "Too many failed login attempts. Please wait before trying again."

    # Audit log must record LOGIN_RATE_LIMITED and never contain plaintext wrong passwords
    logs = call_storage.query_audit_logs(action="LOGIN_RATE_LIMITED", limit=20)["items"]
    assert len(logs) >= 1
    assert "WrongPass" not in str(logs)

    # Advance clock past cooldown -> legitimate user recovers seamlessly
    fake_clock[0] += 65.0
    recovered = _fake_login(api_client, uname, good_pw)
    assert recovered.status_code == 200
    assert "access_token" in recovered.json()


def test_r2_4_unknown_username_anti_enumeration_parity(api_client, super_admin_session, monkeypatch):
    """Unknown usernames produce identical generic error & rate-limit responses as real accounts."""
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_IP_MAX_ATTEMPTS", 4)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_LOCKOUT_SECONDS", 120)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_PROGRESSIVE_DELAY_ENABLED", False)

    ghost_user = f"nonexistent_{uuid.uuid4().hex[:8]}"
    real_user = super_admin_session["username"]

    ghost_401 = [_fake_login(api_client, ghost_user, "BadPass#1") for _ in range(4)]
    assert all(r.status_code == 401 and r.json()["detail"] == "Invalid username or password" for r in ghost_401)
    ghost_429 = _fake_login(api_client, ghost_user, "BadPass#1")
    assert ghost_429.status_code == 429

    # Real user from another trusted proxy IP behaves identically on generic errors
    monkeypatch.setattr(settings, "ADMIN_TRUSTED_PROXY_IPS", ["testclient"])
    hdrs = {"X-Forwarded-For": "203.0.113.55"}
    real_401 = [_fake_login(api_client, real_user, "BadPass#1", headers=hdrs) for _ in range(4)]
    assert all(r.status_code == 401 and r.json()["detail"] == "Invalid username or password" for r in real_401)
    real_429 = _fake_login(api_client, real_user, "BadPass#1", headers=hdrs)
    assert real_429.status_code == 429
    assert real_429.json()["detail"] == ghost_429.json()["detail"]


def test_r2_4_per_ip_throttling_and_global_account_bounded_cooldown(
    api_client, super_admin_session, monkeypatch
):
    """
    - Per-IP limit blocks credential spraying across distinct usernames.
    - Global account limit triggers a bounded cooldown across rotating IPs and resets cleanly afterward.
    """
    monkeypatch.setattr(settings, "ADMIN_LOGIN_PROGRESSIVE_DELAY_ENABLED", False)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_IP_MAX_ATTEMPTS", 6)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_IP_MAX_ATTEMPTS", 5)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_GLOBAL_MAX_ATTEMPTS", 8)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_LOCKOUT_SECONDS", 90)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_GLOBAL_LOCKOUT_SECONDS", 45)
    monkeypatch.setattr(settings, "ADMIN_TRUSTED_PROXY_IPS", ["testclient"])

    # 1. Per-IP spray across distinct usernames from IP 198.51.100.10
    spray_hdrs = {"X-Forwarded-For": "198.51.100.10"}
    for i in range(6):
        r = _fake_login(api_client, f"spray_user_{i}", "BadPass#99", headers=spray_hdrs)
        assert r.status_code == 401
    blocked_ip = _fake_login(api_client, "brand_new_user", "BadPass#99", headers=spray_hdrs)
    assert blocked_ip.status_code == 429

    # 2. Global account limit across 8 rotating IPs -> temporarily blocks even a fresh 9th IP
    fake_clock = [1_700_100_000.0]
    monkeypatch.setattr(time, "time", lambda: fake_clock[0])

    uname = super_admin_session["username"]
    good_pw = super_admin_session["password"]
    for i in range(8):
        rot_hdrs = {"X-Forwarded-For": f"198.51.101.{10 + i}"}
        r = _fake_login(api_client, uname, "BadGlobal#1", headers=rot_hdrs)
        assert r.status_code == 401

    fresh_ip_blocked = _fake_login(
        api_client, uname, good_pw, headers={"X-Forwarded-For": "198.51.101.200"}
    )
    assert fresh_ip_blocked.status_code == 429

    # Bounded cooldown expires after 45s -> avoids permanent DoS lockout abuse
    fake_clock[0] += 50.0
    recovered = _fake_login(
        api_client, uname, good_pw, headers={"X-Forwarded-For": "198.51.101.200"}
    )
    assert recovered.status_code == 200


def test_r2_4_untrusted_proxy_cannot_spoof_xff_ip(api_client, super_admin_session, monkeypatch):
    """Direct untrusted clients sending changing X-Forwarded-For headers cannot bypass per-IP rate limiting."""
    monkeypatch.setattr(settings, "ADMIN_TRUSTED_PROXY_IPS", [])
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_IP_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_LOCKOUT_SECONDS", 60)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_PROGRESSIVE_DELAY_ENABLED", False)

    uname = super_admin_session["username"]
    for i in range(3):
        spoof_hdrs = {"X-Forwarded-For": f"203.0.113.{100 + i}"}
        r = _fake_login(api_client, uname, "Wrong#1", headers=spoof_hdrs)
        assert r.status_code == 401

    # Next attempt with yet another spoofed XFF header is still throttled because peer host is untrusted
    r_blocked = _fake_login(
        api_client, uname, super_admin_session["password"], headers={"X-Forwarded-For": "203.0.113.250"}
    )
    assert r_blocked.status_code == 429


def test_r2_4_progressive_delay_triggers_before_lockout(api_client, super_admin_session, monkeypatch):
    """Progressive async delay executes on failures >= 3 before hard lockout without blocking event loop errors."""
    delays: List[float] = []

    async def _capture_sleep(secs: float):
        delays.append(secs)

    monkeypatch.setattr(asyncio, "sleep", _capture_sleep)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_PROGRESSIVE_DELAY_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_MAX_DELAY_SECONDS", 3.0)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_IP_MAX_ATTEMPTS", 5)

    uname = super_admin_session["username"]
    for i in range(4):
        r = _fake_login(api_client, uname, f"WrongDelay#{i}")
        assert r.status_code == 401

    # Failures 3 and 4 trigger progressive backoff (0.5s, 1.0s)
    assert delays == [0.5, 1.0]


def test_r2_4_concurrent_thread_login_failures_and_multi_process_worker_consistency(
    isolated_test_db, monkeypatch
):
    """
    1. Concurrent failure recording across 12 threads is strictly atomic in SQLite WAL.
    2. Separate OS child processes (simulating multiple Uvicorn workers) share rate limits.
    """
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_IP_MAX_ATTEMPTS", 5)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_IP_MAX_ATTEMPTS", 25)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_GLOBAL_MAX_ATTEMPTS", 25)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_LOCKOUT_SECONDS", 300)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_PROGRESSIVE_DELAY_ENABLED", False)

    limiter = AdminLoginRateLimiter()
    now_ts = time.time()

    def _hit(_i: int):
        return limiter.record_failure("10.1.2.3", "concurrent_user", now_ts=now_ts)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_hit, range(12)))

    # At least one thread must hit exact failure #5 and final pair count must reach 12 cleanly
    counts = sorted(o.pair_fail_count for o in outcomes)
    assert counts[-1] == 12
    assert any(o.locked_now for o in outcomes)
    assert limiter.check_allowed("10.1.2.3", "concurrent_user", now_ts=now_ts).allowed is False

    # Cross-process check: simulate a peer Uvicorn worker process inspecting/updating the exact same DB
    child_code = f"""
import sys
from pathlib import Path
from backend.app.core.config import settings
from backend.app.database.call_storage import call_storage
from backend.app.core.login_rate_limiter import login_rate_limiter

db_p = Path({repr(str(isolated_test_db))})
call_storage.db_path = db_p
call_storage._pg_engine = None
dec = login_rate_limiter.check_allowed("10.1.2.3", "concurrent_user", now_ts={now_ts + 1.0})
assert not dec.allowed, f"Worker B failed to see Worker A lockout: {{dec}}"
# Trigger lockout on a second IP in Worker B
for _ in range(5):
    login_rate_limiter.record_failure("10.9.9.9", "worker_b_user", now_ts={now_ts + 1.0})
print("WORKER_B_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", child_code],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    assert "WORKER_B_OK" in proc.stdout

    # Worker A now immediately sees Worker B's lockout
    assert limiter.check_allowed("10.9.9.9", "worker_b_user", now_ts=now_ts + 2.0).allowed is False


def test_r2_4_redis_lua_path_and_unavailable_fallback_or_fail_closed(
    api_client, super_admin_session, monkeypatch
):
    """
    Verifies:
    - Healthy Redis uses atomic Lua script backend='redis'.
    - Redis outage with default settings falls back safely to SQLite WAL (never bypasses protection).
    - Redis outage with ADMIN_LOGIN_RL_FAIL_CLOSED_ON_REDIS_OUTAGE=True returns controlled 503.
    """
    class _FakeRedis:
        def __init__(self):
            self.counts: Dict[str, int] = {}
            self.locks: Dict[str, float] = {}
            self.eval_calls = 0

        def eval(self, script: str, numkeys: int, *args):
            self.eval_calls += 1
            keys = list(args[:numkeys])
            argv = list(args[numkeys:])
            now = time.time()
            if "PTTL" in script and "INCR" not in script:
                for idx, lk in enumerate(keys, start=1):
                    exp = self.locks.get(lk, 0.0)
                    if exp > now:
                        return [idx, max(1, int(exp - now + 0.999))]
                return [0, 0]
            # record script
            cnt_key, lock_key = keys[0], keys[1]
            max_att = int(argv[1])
            lock_sec = int(argv[2])
            cnt = self.counts.get(cnt_key, 0) + 1
            self.counts[cnt_key] = cnt
            if cnt >= max_att:
                self.locks[lock_key] = now + lock_sec
                self.counts.pop(cnt_key, None)
                return [cnt, 1, lock_sec]
            return [cnt, 0, 0]

        def delete(self, *keys):
            for k in keys:
                self.counts.pop(k, None)
                self.locks.pop(k, None)

    class _FakeMgr:
        is_configured = True
        def __init__(self, client):
            self._client = client
            self.ok = 0
            self.fail = 0
        def get_client(self):
            return self._client
        def record_success(self):
            self.ok += 1
        def record_failure(self, _e):
            self.fail += 1

    fake_redis = _FakeRedis()
    fake_mgr = _FakeMgr(fake_redis)
    limiter = AdminLoginRateLimiter()
    monkeypatch.setattr(limiter, "_get_redis_conn_manager", lambda: fake_mgr)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_IP_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_LOCKOUT_SECONDS", 60)

    for _ in range(3):
        out = limiter.record_failure("10.0.0.1", "redis_user")
        assert out.backend == "redis"
    dec = limiter.check_allowed("10.0.0.1", "redis_user")
    assert dec.allowed is False and dec.backend == "redis"
    assert fake_redis.eval_calls > 0

    # Simulate Redis outage -> default falls back cleanly to SQLite WAL protection (not bypassed)
    fake_mgr._client = None
    monkeypatch.setattr(settings, "ADMIN_LOGIN_RL_FAIL_CLOSED_ON_REDIS_OUTAGE", False)
    for _ in range(3):
        fb = limiter.record_failure("10.0.0.2", "fallback_user")
        assert fb.backend == "sqlite_wal"
    assert limiter.check_allowed("10.0.0.2", "fallback_user").allowed is False

    # Simulate Redis outage with fail-closed policy enabled -> API returns controlled 503
    from backend.app.core import login_rate_limiter as rl_mod
    monkeypatch.setattr(rl_mod.login_rate_limiter, "_get_redis_conn_manager", lambda: fake_mgr)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_RL_FAIL_CLOSED_ON_REDIS_OUTAGE", True)
    resp_503 = _fake_login(api_client, super_admin_session["username"], super_admin_session["password"])
    assert resp_503.status_code == 503


def test_r2_2_admin_user_edit_rbac_validation_session_revocation_and_audit(
    api_client, super_admin_session, provision_role_user, auth_headers
):
    """
    Verifies PATCH /api/admin/users/{id}:
    - Non-SUPER_ADMIN denied (403)
    - Blank full_name / password rejected (400/422)
    - Self-demotion & self-deactivation denied (400)
    - Role + password reset updates user, revokes old JWT sessions, allows login with new password,
      and writes USER_UPDATED audit entry with zero plaintext password leakage.
    """
    target = provision_role_user("CALL_REVIEWER", username_prefix="r2_edit_u")
    target_uid = target["user"]["user_id"]
    new_pw = f"RotatedSecret#{uuid.uuid4().hex[:6]}!"

    # OPERATIONS_MANAGER & AUDITOR_READ_ONLY cannot edit users
    assert (
        api_client.patch(
            f"/api/admin/users/{target_uid}",
            headers=auth_headers("OPERATIONS_MANAGER"),
            json={"full_name": "Unauthorized Edit"},
        ).status_code
        == 403
    )
    assert (
        api_client.patch(
            f"/api/admin/users/{target_uid}",
            headers=auth_headers("AUDITOR_READ_ONLY"),
            json={"role": "COMPLAINT_OFFICER"},
        ).status_code
        == 403
    )

    # Blank full_name / blank password rejected
    assert (
        api_client.patch(
            f"/api/admin/users/{target_uid}",
            headers=super_admin_session["headers"],
            json={"full_name": "   "},
        ).status_code
        == 400
    )
    assert (
        api_client.patch(
            f"/api/admin/users/{target_uid}",
            headers=super_admin_session["headers"],
            json={"password": ""},
        ).status_code
        == 422
    )

    # Self-demotion / self-deactivation rejected
    self_uid = super_admin_session["user"]["user_id"]
    assert (
        api_client.patch(
            f"/api/admin/users/{self_uid}",
            headers=super_admin_session["headers"],
            json={"role": "OPERATIONS_MANAGER"},
        ).status_code
        == 400
    )
    assert (
        api_client.patch(
            f"/api/admin/users/{self_uid}",
            headers=super_admin_session["headers"],
            json={"is_active": False},
        ).status_code
        == 400
    )

    # Valid edit of full_name + role + password
    upd = api_client.patch(
        f"/api/admin/users/{target_uid}",
        headers=super_admin_session["headers"],
        json={"full_name": "Promoted Officer R2", "role": "COMPLAINT_OFFICER", "password": new_pw},
    )
    assert upd.status_code == 200
    body = upd.json()
    assert body["full_name"] == "Promoted Officer R2"
    assert body["role"] == "COMPLAINT_OFFICER"
    assert "password_hash" not in body

    # Old JWT immediately revoked
    assert api_client.get("/api/admin/auth/me", headers=target["headers"]).status_code == 401

    # Old password fails, new password succeeds
    assert _fake_login(api_client, target["username"], target["password"]).status_code == 401
    re_login = _fake_login(api_client, target["username"], new_pw)
    assert re_login.status_code == 200
    assert re_login.json()["user"]["role"] == "COMPLAINT_OFFICER"

    # Audit log sanitized: records USER_UPDATED without leaking new_pw
    logs = [
        r
        for r in call_storage.query_audit_logs(action="USER_UPDATED", limit=25)["items"]
        if r.get("resource_id") == target_uid
    ]
    assert len(logs) >= 1
    assert new_pw not in str(logs[0])
    assert "password" in (logs[0].get("details") or {}).get("changed_fields", [])


def test_r2_3_incident_severity_assignee_update_unassign_rbac_and_audit(
    api_client, auth_headers, role_sessions
):
    """
    Verifies PATCH /api/admin/incidents/{id}:
    - Validates SEV-1..SEV-4 and active assignee existence
    - Cleanly unassigns when assigned_to_user_id='' (stores NULL, not empty string)
    - Records updates in incident_updates timeline & audit logs
    - Enforces RBAC denial (403) for unauthorized roles
    """
    mgr_hdrs = auth_headers("OPERATIONS_MANAGER")
    op_uid = role_sessions["SYSTEM_OPERATOR"]["user"]["user_id"]

    created = api_client.post(
        "/api/admin/incidents",
        headers=mgr_hdrs,
        json={"title": "R2 Incident Triage", "description": "Testing R2.3", "severity": "SEV-3", "subsystem": "stt"},
    )
    assert created.status_code == 201
    inc_id = created.json()["incident"]["incident_id"]

    # Unauthorized roles rejected
    for denied in ("COMPLAINT_OFFICER", "CALL_REVIEWER", "AUDITOR_READ_ONLY"):
        assert (
            api_client.patch(
                f"/api/admin/incidents/{inc_id}",
                headers=auth_headers(denied),
                json={"severity": "SEV-1"},
            ).status_code
            == 403
        )

    # Invalid severity & nonexistent assignee rejected
    assert (
        api_client.patch(
            f"/api/admin/incidents/{inc_id}",
            headers=mgr_hdrs,
            json={"severity": "SEV-99"},
        ).status_code
        == 400
    )
    assert (
        api_client.patch(
            f"/api/admin/incidents/{inc_id}",
            headers=mgr_hdrs,
            json={"assigned_to_user_id": "nonexistent-user-id"},
        ).status_code
        == 400
    )

    # Update severity + assignee
    p1 = api_client.patch(
        f"/api/admin/incidents/{inc_id}",
        headers=mgr_hdrs,
        json={"severity": "SEV-1", "assigned_to_user_id": op_uid},
    )
    assert p1.status_code == 200
    inc1 = p1.json()["incident"]
    assert inc1["severity"] == "SEV-1"
    assert inc1["assigned_to_user_id"] == op_uid
    assert "severity=SEV-3->SEV-1" in inc1["updates"][-1]["note"]

    # Clear assignee ("" -> NULL)
    p2 = api_client.patch(
        f"/api/admin/incidents/{inc_id}",
        headers=mgr_hdrs,
        json={"assigned_to_user_id": ""},
    )
    assert p2.status_code == 200
    assert p2.json()["incident"]["assigned_to_user_id"] is None

    # Verify audit log recorded previous_severity and assigned_to_user_id
    audit_rows = [
        r
        for r in call_storage.query_audit_logs(action="INCIDENT_UPDATED", limit=25)["items"]
        if r.get("resource_id") == inc_id
    ]
    assert any((r.get("details") or {}).get("previous_severity") == "SEV-3" for r in audit_rows)
