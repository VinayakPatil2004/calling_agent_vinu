"""
Phase 7 regression suite:
- Production & staging Redis noeviction + safe maxmemory sizing
- /health/dependencies live SessionStore health_check & is_degraded propagation + secret redaction
- Dockerfile requirements-audio-fallbacks COPY parity
- .dockerignore recursive .env & SQLite exclusion
- docker-compose.staging.yml ADMIN_JWT_SECRET & ALLOWED_HOSTS wiring
- SQLAlchemy 2.1 vs psycopg2 PostgreSQL URL resolution
- Concurrent 4-process SQLite first-start initialization safety
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from dotenv import dotenv_values
from fastapi.testclient import TestClient

from backend.app.database.call_storage import CallStorageEngine, _resolve_sqlalchemy_postgres_url
from backend.app.main import app
from backend.app.orchestrator.conversation_manager import conversation_manager
from backend.app.services.session_store import RedisSessionStore, SharedSQLiteSessionStore

ROOT_DIR = Path(__file__).resolve().parent.parent


def _parse_service_env(compose_path: Path, service_name: str) -> dict[str, str]:
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    env_cfg = data["services"][service_name].get("environment", {})
    result: dict[str, str] = {}
    if isinstance(env_cfg, dict):
        for k, v in env_cfg.items():
            result[str(k)] = "" if v is None else str(v)
    elif isinstance(env_cfg, list):
        for item in env_cfg:
            if isinstance(item, str) and "=" in item:
                k, v = item.split("=", 1)
                result[k.strip()] = v.strip()
    return result


def test_prod_and_staging_compose_enforce_noeviction_and_safe_maxmemory():
    for fname in ("docker-compose.prod.yml", "docker-compose.staging.yml"):
        raw = (ROOT_DIR / fname).read_text(encoding="utf-8")
        assert "allkeys-lru" not in raw
        assert "volatile-lru" not in raw
        data = yaml.safe_load(raw)
        cmd = data["services"]["citylinc-redis"]["command"]
        cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        assert "--appendonly yes" in cmd_str
        assert "--maxmemory-policy noeviction" in cmd_str
        m = re.search(r"--maxmemory\s+(\d+)([mk]b)", cmd_str, flags=re.IGNORECASE)
        assert m is not None, f"{fname} must explicitly configure --maxmemory"
        size_mb = int(m.group(1)) * (1024 if m.group(2).lower() == "gb" else 1)
        assert size_mb >= 512, f"{fname} maxmemory {size_mb}mb is below 512mb minimum"


def test_health_dependencies_reports_healthy_redis_session_store():
    mock_redis_store = MagicMock(spec=RedisSessionStore)
    mock_redis_store.redis_url = "redis://:masked@citylinc-redis:6379/0"
    mock_redis_store.is_degraded = False
    mock_redis_store.health_check.return_value = {
        "status": "healthy",
        "backend": "redis",
        "is_degraded": False,
        "last_error": None,
        "latency_ms": 1.4,
        "max_connections": 50,
    }
    healthy_ctx = {
        "redis_connected": True,
        "mode": "redis",
        "is_degraded": False,
        "consecutive_failures": 0,
        "connection_pool": {"max_connections": 50},
    }

    client = TestClient(app)
    with patch("backend.app.services.conversation_context.context_engine.get_health_status", return_value=healthy_ctx), \
         patch.object(conversation_manager, "store", mock_redis_store):
        resp = client.get("/health/dependencies")

    assert resp.status_code == 200
    body = resp.json()
    assert body["checks"]["redis"] == "healthy"
    assert body["checks"]["session_store"] == "healthy"
    assert body["dependencies"]["session_store"]["status"] == "healthy"
    assert body["dependencies"]["session_store"]["backend"] == "redis"
    assert body["dependencies"]["session_store"]["max_connections"] == 50


def test_health_dependencies_reports_degraded_redis_session_store():
    mock_redis_store = MagicMock(spec=RedisSessionStore)
    mock_redis_store.redis_url = "redis://:masked@citylinc-redis:6379/0"
    mock_redis_store.is_degraded = True
    mock_redis_store.health_check.return_value = {
        "status": "healthy",
        "backend": "redis",
        "is_degraded": True,
        "last_error": "recent timeout",
        "latency_ms": 12.0,
        "max_connections": 50,
    }
    healthy_ctx = {
        "redis_connected": True,
        "mode": "redis",
        "is_degraded": False,
        "consecutive_failures": 0,
        "connection_pool": {"max_connections": 50},
    }

    client = TestClient(app)
    with patch("backend.app.services.conversation_context.context_engine.get_health_status", return_value=healthy_ctx), \
         patch.object(conversation_manager, "store", mock_redis_store):
        resp = client.get("/health/dependencies")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["checks"]["redis"] == "degraded"
    assert body["checks"]["session_store"] == "degraded"
    assert body["dependencies"]["redis"]["is_degraded"] is True
    assert body["dependencies"]["session_store"]["is_degraded"] is True


def test_health_dependencies_reports_unavailable_redis_session_store_without_leaking_secrets():
    mock_redis_store = MagicMock(spec=RedisSessionStore)
    mock_redis_store.redis_url = "redis://:TopSecret99@10.0.0.9:6379/0"
    mock_redis_store.is_degraded = True
    mock_redis_store.health_check.return_value = {
        "status": "unhealthy",
        "backend": "redis",
        "is_degraded": True,
        "last_error": "redis://:TopSecret99@10.0.0.9:6379/0 connection refused",
        "latency_ms": 2001.0,
        "max_connections": 50,
    }
    healthy_ctx = {
        "redis_connected": True,
        "mode": "redis",
        "is_degraded": False,
        "consecutive_failures": 0,
        "connection_pool": {"max_connections": 50},
    }

    client = TestClient(app)
    with patch("backend.app.services.conversation_context.context_engine.get_health_status", return_value=healthy_ctx), \
         patch.object(conversation_manager, "store", mock_redis_store):
        resp = client.get("/health/dependencies")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["checks"]["redis"] == "unavailable"
    assert body["checks"]["session_store"] == "unavailable"
    assert body["dependencies"]["redis"]["connected"] is False
    assert "TopSecret99" not in resp.text
    assert "10.0.0.9" not in resp.text

    # Probe raising exception directly must also degrade cleanly without secret leakage
    mock_redis_store.health_check.side_effect = RuntimeError("redis://:TopSecret99@10.0.0.9:6379/0 crashed")
    with patch("backend.app.services.conversation_context.context_engine.get_health_status", return_value=healthy_ctx), \
         patch.object(conversation_manager, "store", mock_redis_store):
        resp2 = client.get("/health/dependencies")

    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["status"] == "degraded"
    assert body2["checks"]["session_store"] == "unavailable"
    assert body2["checks"]["redis"] == "unavailable"
    assert body2["dependencies"]["redis"]["connected"] is False
    assert "TopSecret99" not in resp2.text
    assert "10.0.0.9" not in resp2.text


def test_sqlite_session_store_health_check(tmp_path: Path):
    db_file = tmp_path / "sess_health.db"
    CallStorageEngine(db_path=db_file)
    store = SharedSQLiteSessionStore(db_path=db_file)

    ok = store.health_check()
    assert ok["status"] == "healthy"
    assert ok["backend"] == "sqlite"
    assert ok["is_degraded"] is False

    with patch.object(store, "_get_connection", side_effect=RuntimeError("disk full")):
        bad = store.health_check()
    assert bad["status"] == "unhealthy"
    assert bad["is_degraded"] is True
    assert "disk full" not in bad["last_error"]


def test_staging_dockerfile_copies_all_prod_requirements():
    req_prod = (ROOT_DIR / "requirements-prod.txt").read_text(encoding="utf-8")
    referenced = re.findall(r"^-r\s+(\S+)", req_prod, flags=re.MULTILINE)
    assert "requirements-audio-fallbacks.txt" in referenced

    for df_name in ("Dockerfile", "Dockerfile.prod"):
        df_text = (ROOT_DIR / df_name).read_text(encoding="utf-8")
        for req_file in referenced + ["requirements-prod.txt"]:
            assert req_file in df_text, f"{df_name} missing COPY for {req_file}"


def test_dockerignore_excludes_recursive_env_and_sqlite_artifacts():
    lines = {
        ln.strip()
        for ln in (ROOT_DIR / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    }
    for required in (
        "**/.env",
        "**/.env.*",
        "!**/.env.example",
        "!**/.env.staging.example",
        "!**/.env.production.example",
        "**/*.db",
        "**/*.db-wal",
        "**/*.db-shm",
        "**/*.sqlite",
        "**/*.sqlite3",
        "**/__pycache__",
    ):
        assert required in lines, f".dockerignore missing recursive pattern: {required}"


def test_staging_compose_and_example_declare_required_security_env_vars():
    env_map = _parse_service_env(ROOT_DIR / "docker-compose.staging.yml", "citylinc-backend")
    assert env_map.get("ENVIRONMENT") == "staging"
    assert env_map.get("UVICORN_WORKERS") == "1"
    assert env_map.get("DATABASE_URL") == ""
    assert "false" in env_map.get("PASS_BOOKING_ENABLED", "")
    assert "true" in env_map.get("WEBHOOK_AUTH_REQUIRED", "")

    for required_fail_closed_var in (
        "ADMIN_JWT_SECRET",
        "POLICY_ADMIN_API_KEY",
        "VOICELINK_AUTH_TOKEN",
        "ALLOWED_ORIGINS",
        "ALLOWED_HOSTS",
    ):
        assert required_fail_closed_var in env_map
        val = env_map[required_fail_closed_var]
        assert f"${{{required_fail_closed_var}:?" in val, (
            f"Compose must fail closed when {required_fail_closed_var} is unset, got: {val}"
        )

    assert "REDIS_PASSWORD:?" in env_map.get("REDIS_URL", "")

    stg_ex = dotenv_values(ROOT_DIR / ".env.staging.example")
    assert stg_ex.get("ENVIRONMENT") == "staging"
    assert stg_ex.get("WEBHOOK_AUTH_REQUIRED") == "true"
    assert stg_ex.get("PASS_BOOKING_ENABLED") == "false"
    assert stg_ex.get("ALLOWED_HOSTS")
    assert stg_ex.get("ALLOWED_ORIGINS")
    for secret_key in (
        "ADMIN_JWT_SECRET",
        "POLICY_ADMIN_API_KEY",
        "REDIS_PASSWORD",
        "VOICELINK_AUTH_TOKEN",
        "ADMIN_BOOTSTRAP_PASSWORD",
    ):
        assert secret_key in stg_ex, f".env.staging.example must declare {secret_key}"
        assert (stg_ex.get(secret_key) or "") == "", (
            f".env.staging.example must keep {secret_key} empty (no placeholder/default secrets)"
        )


def test_resolve_sqlalchemy_postgres_url_handles_sqlalchemy21_psycopg2_fallback():
    with patch("importlib.util.find_spec", side_effect=lambda name: object() if name == "psycopg2" else None):
        assert (
            _resolve_sqlalchemy_postgres_url("postgresql://user:pw@db.example:5432/postgres")
            == "postgresql+psycopg2://user:pw@db.example:5432/postgres"
        )
        assert (
            _resolve_sqlalchemy_postgres_url("postgres://user:pw@db.example:5432/postgres")
            == "postgresql+psycopg2://user:pw@db.example:5432/postgres"
        )
        assert (
            _resolve_sqlalchemy_postgres_url("postgresql+psycopg://user:pw@db.example:5432/postgres")
            == "postgresql+psycopg://user:pw@db.example:5432/postgres"
        )

    with patch("importlib.util.find_spec", side_effect=lambda name: object() if name in ("psycopg", "psycopg2") else None):
        assert (
            _resolve_sqlalchemy_postgres_url("postgres://user:pw@db.example:5432/postgres")
            == "postgresql://user:pw@db.example:5432/postgres"
        )


def test_concurrent_multiprocess_sqlite_first_init_has_zero_lock_failures(tmp_path: Path):
    db_file = tmp_path / "concurrent_boot.db"
    worker_code = (
        "import sys; from pathlib import Path; "
        "from backend.app.database.call_storage import CallStorageEngine; "
        "from backend.app.services.session_store import SharedSQLiteSessionStore, UnifiedSession; "
        "p = Path(sys.argv[1]); wid = sys.argv[2]; "
        "CallStorageEngine(db_path=p); "
        "st = SharedSQLiteSessionStore(db_path=p); "
        "sess = UnifiedSession(session_id=f'boot_{wid}'); "
        "assert st.save_cas(sess, expected_version=0, expected_generation=sess.generation_id) == 1; "
        "print('OK', wid)"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT_DIR)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_code, str(db_file), str(i)],
            cwd=str(ROOT_DIR),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(4)
    ]
    outputs = []
    for p in procs:
        out, err = p.communicate(timeout=30)
        outputs.append((p.returncode, out.strip(), err.strip()))

    assert all(rc == 0 for rc, _, _ in outputs), f"Concurrent worker failures: {outputs}"
