"""
E2E Fixtures and Isolation Guard for tests/e2e_admin_console/.
Automatically inherits tests/conftest.py (isolated_test_db, mock_sarvam_tts,
mock_sarvam_stt, mock_llm_client, reset_circuit_breaker_isolation).

IMPORTANT: Do NOT import unimplemented/internal admin modules at module top level.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest
import uvicorn
from fastapi.testclient import TestClient

from backend.app.core.config import settings
from backend.app.database.call_storage import call_storage
from backend.app.main import app
from backend.app.services.circuit_breaker import groq_circuit_breaker, openai_circuit_breaker
from backend.app.services.conversation_context import context_engine
from backend.app.services.timezone_utils import get_ist_business_date, get_utc_now
from tests.e2e_admin_console.helpers import (
    ALL_6_ROLES,
    CDPBrowserSession,
    create_admin_user,
    free_tcp_port,
    login_admin,
    try_login_admin,
)


@pytest.fixture(autouse=True)
def e2e_isolation_guard(isolated_test_db, monkeypatch):
    """
    Strengthens tests/conftest.py isolation for E2E tests:
    1. Disables call_storage._pg_engine so backend/.env DATABASE_URL never writes to Supabase.
    2. Preserves ENVIRONMENT='development' and PILOT_MODE_ENABLED=False defaults.
    3. Resets groq_circuit_breaker and openai_circuit_breaker (conftest only resets sarvam).
    4. Restores context_engine.semantic_corrections after each test.
    """
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "PILOT_MODE_ENABLED", False)

    groq_circuit_breaker.reset()
    openai_circuit_breaker.reset()
    orig_corrections = dict(getattr(context_engine, "semantic_corrections", {}))

    yield isolated_test_db

    groq_circuit_breaker.reset()
    openai_circuit_breaker.reset()
    if hasattr(context_engine, "semantic_corrections"):
        context_engine.semantic_corrections = orig_corrections


@pytest.fixture
def api_client(e2e_isolation_guard):
    """Function-scoped TestClient running FastAPI lifespan against isolated_test_db."""
    with TestClient(app) as client:
        yield client


def _discover_super_admin_candidates(db_path: Path) -> List[Tuple[str, str]]:
    """
    Resolves candidate SUPER_ADMIN (username, password) pairs in documented priority order:
    1. E2E_ADMIN_USERNAME / E2E_ADMIN_PASSWORD environment overrides
    2. settings.ADMIN_BOOTSTRAP_* / ADMIN_DEFAULT_* / ADMIN_SEED_*
    3. admin_users table lookup for role='SUPER_ADMIN' paired with configured/dev passwords
    """
    candidates: List[Tuple[str, str]] = []

    env_user = os.getenv("E2E_ADMIN_USERNAME", "").strip()
    env_pass = os.getenv("E2E_ADMIN_PASSWORD", "").strip()
    if env_user and env_pass:
        candidates.append((env_user, env_pass))

    pw_pool: List[str] = []
    if hasattr(settings, "get_effective_bootstrap_password"):
        try:
            eff = settings.get_effective_bootstrap_password()
            if eff:
                pw_pool.append(str(eff))
        except Exception:
            pass

    for u_attr, p_attr in (
        ("ADMIN_BOOTSTRAP_USERNAME", "ADMIN_BOOTSTRAP_PASSWORD"),
        ("ADMIN_DEFAULT_USERNAME", "ADMIN_DEFAULT_PASSWORD"),
        ("ADMIN_SEED_USERNAME", "ADMIN_SEED_PASSWORD"),
    ):
        u_val = str(getattr(settings, u_attr, "") or "").strip()
        p_val = str(getattr(settings, p_attr, "") or "").strip()
        if p_val and p_val not in pw_pool:
            pw_pool.append(p_val)
        if u_val and p_val:
            candidates.append((u_val, p_val))

    for fallback_pw in ("CityLinc@Admin2026!", "Admin@123456", "admin1234"):
        if fallback_pw not in pw_pool:
            pw_pool.append(fallback_pw)

    try:
        conn = sqlite3.connect(str(db_path))
        try:
            cur = conn.execute(
                "SELECT username FROM admin_users WHERE role='SUPER_ADMIN' AND is_active=1 ORDER BY created_at ASC"
            )
            db_usernames = [str(row[0]) for row in cur.fetchall() if row and row[0]]
        finally:
            conn.close()
    except Exception:
        db_usernames = []

    for uname in db_usernames:
        for pw in pw_pool:
            candidates.append((uname, pw))

    for uname in ("admin", "superadmin"):
        for pw in pw_pool:
            candidates.append((uname, pw))

    # Preserve order while deduplicating
    seen = set()
    unique: List[Tuple[str, str]] = []
    for pair in candidates:
        if pair not in seen:
            seen.add(pair)
            unique.append(pair)
    return unique


@pytest.fixture
def super_admin_session(api_client: TestClient, isolated_test_db: Path) -> Dict[str, Any]:
    """Authenticates the bootstrap SUPER_ADMIN via POST /api/admin/auth/login."""
    candidates = _discover_super_admin_candidates(isolated_test_db)
    last_error = ""
    for username, password in candidates:
        resp = try_login_admin(api_client, username, password)
        if resp.status_code == 200:
            body = resp.json()
            token = body.get("access_token")
            assert isinstance(token, str) and len(token.split(".")) == 3
            user = body.get("user") if isinstance(body.get("user"), dict) else {}
            return {
                "username": username,
                "password": password,
                "access_token": token,
                "user": user,
                "headers": {"Authorization": f"Bearer {token}"},
                "raw": body,
            }
        last_error = f"{username}: HTTP {resp.status_code} {resp.text[:180]}"
    raise AssertionError(
        "Unable to authenticate bootstrap SUPER_ADMIN via POST /api/admin/auth/login. "
        f"Tried {len(candidates)} candidate(s). Last response: {last_error}"
    )


@pytest.fixture
def provision_role_user(api_client: TestClient, super_admin_session: Dict[str, Any]) -> Callable[..., Dict[str, Any]]:
    """Factory fixture that creates an admin user for a given role and logs them in."""
    def _create_and_login(
        role: str,
        username_prefix: Optional[str] = None,
        password: str = "E2E#RolePass2026!",
    ) -> Dict[str, Any]:
        uname = f"{username_prefix or role.lower()}_{uuid.uuid4().hex[:6]}"
        create_resp = create_admin_user(
            api_client,
            super_admin_session["headers"],
            username=uname,
            password=password,
            role=role,
        )
        assert create_resp.status_code in (200, 201), (
            f"Failed creating user '{uname}' ({role}): {create_resp.status_code} -> {create_resp.text}"
        )
        session = login_admin(api_client, uname, password)
        session["username"] = uname
        session["password"] = password
        session["role"] = role
        created_body = create_resp.json()
        if isinstance(created_body, dict):
            user_obj = created_body.get("user") if isinstance(created_body.get("user"), dict) else created_body
            if user_obj.get("user_id") and not session["user"].get("user_id"):
                session["user"]["user_id"] = user_obj["user_id"]
        return session

    return _create_and_login


@pytest.fixture
def role_sessions(
    super_admin_session: Dict[str, Any],
    provision_role_user: Callable[..., Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Provides authenticated sessions for all 6 contracted RBAC roles."""
    sessions: Dict[str, Dict[str, Any]] = {"SUPER_ADMIN": super_admin_session}
    for role in ALL_6_ROLES:
        if role == "SUPER_ADMIN":
            continue
        sessions[role] = provision_role_user(role)
    return sessions


@pytest.fixture
def auth_headers(role_sessions: Dict[str, Dict[str, Any]]) -> Callable[[str], Dict[str, str]]:
    """Returns Authorization header dict for any of the 6 RBAC roles."""
    def _get(role: str) -> Dict[str, str]:
        assert role in role_sessions, f"Unknown RBAC role requested: {role}"
        return dict(role_sessions[role]["headers"])

    return _get


@pytest.fixture
def seeded_telephony_data(isolated_test_db: Path) -> Dict[str, Any]:
    """
    Seeds representative Nashik Transit calls, transcripts, evaluations,
    and semantic corrections inside isolated_test_db.
    """
    today_ist = get_ist_business_date()
    c1 = f"call_e2e_mr_{uuid.uuid4().hex[:8]}"
    c2 = f"call_e2e_hi_{uuid.uuid4().hex[:8]}"
    c3 = f"call_e2e_rej_{uuid.uuid4().hex[:8]}"

    call_storage.record_call(
        c1,
        provider="exotel",
        from_number="+919876543210",
        status="completed",
        duration_seconds=65.0,
        transcription="Caller 9876543210 reported conductor overcharge on Route 131",
    )
    call_storage.update_call_metadata(c1, stream_sid="stream_mr_01", detected_language="mr-IN")
    call_storage.update_recording_url(c1, f"https://recordings.example.local/{c1}.mp3")
    call_storage.save_turn(
        call_id=c1,
        turn_index=0,
        role="assistant",
        user_text="नमस्कार, माझा नंबर 9876543210 आहे, पंचवटी बस माहिती हवी आहे",
        bot_response="मार्ग 131 निमाणी ते पंचवटी उपलब्ध आहे.",
        speech_text="मार्ग एकशे एकतीस उपलब्ध आहे.",
        language="mr-IN",
        intent="route_search",
        latency_ms=145.0,
    )
    call_storage.save_turn(
        call_id=c1,
        turn_index=1,
        role="assistant",
        user_text="कंडक्टरने जास्त पैसे घेतले, तक्रार नोंदवायची आहे",
        bot_response="आपली तक्रार नोंदवली आहे.",
        speech_text="आपली तक्रार नोंदवली आहे.",
        language="mr-IN",
        intent="complaint_and_dispute",
        latency_ms=175.5,
    )
    call_storage.save_call_evaluation(
        call_id=c1,
        overall_rating="fair",
        satisfaction_score=3,
        summary="Citizen reported fare overcharge; complaint intent matched.",
        breakdowns_count=1,
        eval_details={"notes": "Grievance escalated", "turn_count": 2},
    )

    call_storage.record_call(
        c2,
        provider="exotel",
        from_number="+919823012345",
        status="completed",
        duration_seconds=45.0,
        transcription="Hindi fare inquiry",
    )
    call_storage.update_call_metadata(c2, stream_sid="stream_hi_02", detected_language="hi-IN")
    call_storage.save_turn(
        call_id=c2,
        turn_index=0,
        role="assistant",
        user_text="CBS से नाशिक रोड का किराया कितना है?",
        bot_response="किराया 23 रुपये है.",
        speech_text="किराया तेईस रुपये है.",
        language="hi-IN",
        intent="fare",
        latency_ms=130.0,
    )
    call_storage.save_turn(
        call_id=c2,
        turn_index=1,
        role="assistant",
        user_text="शिर्डी बस कधी सुटते?",
        bot_response="ही सेवा फक्त नाशिक शहर बससाठी आहे.",
        speech_text="ही सेवा फक्त नाशिक शहर बससाठी आहे.",
        language="hi-IN",
        intent="out_of_domain",
        latency_ms=190.0,
    )

    call_storage.record_call(
        c3,
        provider="exotel",
        from_number="+919911223344",
        status="rejected_limit",
        duration_seconds=0.0,
        transcription="daily_limit_exceeded",
    )
    call_storage.update_call_metadata(c3, detected_language="en-IN")

    corr_id = call_storage.save_semantic_correction(
        user_utterance="नाशिक ते त्र्यंबकेश्वर पास",
        normalized_utterance="nashik te tryambakeshwar pass",
        detected_intent="general",
        corrected_intent="pass_inquiry",
        source_call_id=c1,
        confidence=0.84,
        status="pending_approval",
    )

    return {
        "ist_date": today_ist,
        "call_ids": [c1, c2, c3],
        "primary_call_id": c1,
        "secondary_call_id": c2,
        "rejected_call_id": c3,
        "raw_phones": ["+919876543210", "+919823012345", "+919911223344"],
        "correction_id": corr_id,
    }


@pytest.fixture
def live_admin_server(e2e_isolation_guard):
    """
    Runs FastAPI app in an in-process uvicorn.Server thread on 127.0.0.1:<free_port>.
    Shares isolated_test_db, _pg_engine=None, and offline STT/TTS/LLM mocks.
    """
    port = free_tcp_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        access_log=False,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None

    thread = threading.Thread(target=server.run, daemon=True, name=f"e2e-uvicorn-{port}")
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 12.0
    ready = False
    while time.monotonic() < deadline:
        if server.started:
            try:
                with urllib.request.urlopen(f"{base_url}/health/live", timeout=1.0) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                pass
        if not thread.is_alive():
            break
        time.sleep(0.1)

    if not ready:
        server.should_exit = True
        thread.join(timeout=5)
        raise RuntimeError(f"In-process uvicorn server failed to become ready on {base_url}")

    try:
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=8)


@pytest.fixture
async def cdp_browser(tmp_path: Path):
    """Provides an offline headless Chrome CDP session bound to an isolated temp profile."""
    session = CDPBrowserSession(user_data_dir=tmp_path / f"chrome_prof_{uuid.uuid4().hex[:6]}")
    await session.start()
    try:
        yield session
    finally:
        await session.close()
