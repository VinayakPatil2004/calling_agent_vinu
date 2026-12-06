"""
Phase 1 — Session Store Reliability & Fail-Closed Contract Regression Suite.

Covers:
1. SessionStoreUnavailableError hierarchy (derives from RuntimeError).
2. RedisSessionStore fail-closed contracts (get/save/delete/scan/expire/clear),
   removal of worker-local fallback, degraded/healthy state transitions,
   bounded ConnectionPool settings, and explicit bounded health_check().
3. SharedSQLiteSessionStore fail-closed contracts (connect, get, save, delete,
   cleanup_expired, count, get_all_ids, clear), missing-key None semantics,
   safe connection closing, and WAL/synchronous pragma preservation.
4. create_session_store() factory backend validation, production/staging
   fail-closed guards, explicit selection vs non-silent REDIS_URL handling,
   and SessionStoreInterface / ContextEngine standalone compatibility.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from backend.app.core.config import settings
from backend.app.database.call_storage import CallStorageEngine
from backend.app.services.conversation_context import ContextEngine
from backend.app.services.session_store import (
    InMemoryTTLSessionStore,
    RedisSessionStore,
    SessionStoreInterface,
    SessionStoreUnavailableError,
    SharedSQLiteSessionStore,
    UnifiedSession,
    create_session_store,
)


def _make_redis_store(mock_client: MagicMock) -> RedisSessionStore:
    with patch("redis.ConnectionPool.from_url") as mock_pool_cls, patch(
        "redis.Redis", return_value=mock_client
    ):
        mock_pool = MagicMock()
        mock_pool.max_connections = 50
        mock_pool.connection_kwargs = {"socket_timeout": 2.0, "health_check_interval": 30}
        mock_pool_cls.return_value = mock_pool
        return RedisSessionStore(redis_url="redis://127.0.0.1:6379/0", ttl_seconds=900, max_connections=50)


class TestErrorHierarchyAndInterface:
    def test_error_derives_from_runtime_error(self):
        assert issubclass(SessionStoreUnavailableError, RuntimeError)

    def test_interface_compatibility(self, tmp_path: Path):
        mem = InMemoryTTLSessionStore(max_size=10)
        sqlite_store = SharedSQLiteSessionStore(db_path=tmp_path / "iface.db")
        redis_store = _make_redis_store(MagicMock())
        assert isinstance(mem, SessionStoreInterface)
        assert isinstance(sqlite_store, SessionStoreInterface)
        assert isinstance(redis_store, SessionStoreInterface)

    def test_context_engine_standalone_fallback_preserved(self):
        engine = ContextEngine(redis_url="")
        assert engine.is_redis_available is False
        assert engine.get_health_status()["mode"] == "standalone"
        ctx = engine.get_or_create_context("phase1_standalone_check", language="mr-IN")
        assert ctx.session_id == "phase1_standalone_check"


class TestRedisSessionStoreContracts:
    def test_missing_key_returns_none_and_stays_healthy(self):
        client = MagicMock()
        client.get.return_value = None
        store = _make_redis_store(client)

        res = store.get("missing_sid")
        assert res is None
        assert store.is_degraded is False
        assert store.last_error is None
        assert store.last_healthy_at is not None

    def test_no_worker_local_fallback_on_save_or_get_failure(self):
        client = MagicMock()
        client.setex.side_effect = ConnectionError("redis down during save")
        store = _make_redis_store(client)
        assert not hasattr(store, "_local_fallback")

        sess = UnifiedSession(session_id="no_local_fb")
        with pytest.raises(SessionStoreUnavailableError):
            store.save(sess)
        assert store.is_degraded is True
        assert "save" in (store.last_error or "")

        client.get.return_value = None
        assert store.get("no_local_fb") is None

    def test_get_failure_raises_and_marks_degraded(self):
        client = MagicMock()
        client.get.side_effect = TimeoutError("redis get timeout")
        store = _make_redis_store(client)

        with pytest.raises(SessionStoreUnavailableError):
            store.get("sid_1")
        assert store.is_degraded is True
        assert "get(sid_1)" in (store.last_error or "")

    def test_expire_failure_during_get_raises_and_marks_degraded(self):
        client = MagicMock()
        sess = UnifiedSession(session_id="sid_expire")
        import json

        client.get.return_value = json.dumps(sess.to_dict())
        client.expire.side_effect = OSError("redis expire failed")
        store = _make_redis_store(client)

        with pytest.raises(SessionStoreUnavailableError):
            store.get("sid_expire")
        assert store.is_degraded is True
        assert "expire(sid_expire)" in (store.last_error or "")

    def test_delete_failure_raises_and_marks_degraded(self):
        client = MagicMock()
        client.delete.side_effect = ConnectionError("redis delete failed")
        store = _make_redis_store(client)

        with pytest.raises(SessionStoreUnavailableError):
            store.delete("sid_del")
        assert store.is_degraded is True
        assert "delete(sid_del)" in (store.last_error or "")

    def test_scan_and_count_failure_raises_and_marks_degraded(self):
        client = MagicMock()
        client.scan.side_effect = ConnectionError("redis scan failed")
        store = _make_redis_store(client)

        with pytest.raises(SessionStoreUnavailableError):
            store.get_all_ids()
        assert store.is_degraded is True

        with pytest.raises(SessionStoreUnavailableError):
            store.count()
        assert store.is_degraded is True

    def test_clear_failure_raises_on_scan_and_delete(self):
        client = MagicMock()
        client.scan.side_effect = ConnectionError("redis clear scan failed")
        store = _make_redis_store(client)

        with pytest.raises(SessionStoreUnavailableError):
            store.clear()
        assert store.is_degraded is True

        client.scan.side_effect = None
        client.scan.return_value = (0, ["citylinc:unified_session:s1"])
        client.delete.side_effect = ConnectionError("redis clear delete failed")
        with pytest.raises(SessionStoreUnavailableError):
            store.clear()
        assert store.is_degraded is True

    def test_recovery_resets_degraded_state(self):
        client = MagicMock()
        client.setex.side_effect = ConnectionError("temporary blip")
        store = _make_redis_store(client)

        with pytest.raises(SessionStoreUnavailableError):
            store.save(UnifiedSession(session_id="recover_sid"))
        assert store.is_degraded is True

        client.setex.side_effect = None
        store.save(UnifiedSession(session_id="recover_sid"))
        assert store.is_degraded is False
        assert store.last_error is None
        assert store.last_healthy_at is not None

    def test_bounded_pool_and_explicit_health_check(self):
        client = MagicMock()
        client.ping.return_value = True
        with patch("redis.ConnectionPool.from_url") as mock_pool_cls, patch(
            "redis.Redis", return_value=client
        ):
            mock_pool = MagicMock()
            mock_pool.max_connections = 50
            mock_pool.connection_kwargs = {"socket_timeout": 2.0, "health_check_interval": 30}
            mock_pool_cls.return_value = mock_pool
            store = RedisSessionStore(redis_url="redis://127.0.0.1:6379/0", max_connections=50)

            kwargs = mock_pool_cls.call_args.kwargs
            assert kwargs["max_connections"] == 50
            assert kwargs["socket_timeout"] == 2.0
            assert kwargs["socket_connect_timeout"] == 2.0
            assert kwargs["health_check_interval"] == 30

        ok = store.health_check(timeout_seconds=1.5)
        assert ok["status"] == "healthy"
        assert ok["is_degraded"] is False

        client.ping.side_effect = TimeoutError("ping timed out")
        bad = store.health_check(timeout_seconds=1.0)
        assert bad["status"] == "unhealthy"
        assert bad["is_degraded"] is True
        assert store.is_degraded is True

        # Hung ping must return unhealthy within bounded timeout rather than blocking
        def _slow_ping():
            time.sleep(0.8)
            return True

        client.ping.side_effect = _slow_ping
        t0 = time.monotonic()
        hung = store.health_check(timeout_seconds=0.15)
        elapsed = time.monotonic() - t0
        assert hung["status"] == "unhealthy"
        assert hung["is_degraded"] is True
        assert elapsed < 0.5

        with pytest.raises(ValueError):
            RedisSessionStore(redis_url="redis://127.0.0.1:6379/0", max_connections=0)


class TestSharedSQLiteSessionStoreContracts:
    def test_wal_synchronous_missing_get_and_crud(self, tmp_path: Path):
        db_file = tmp_path / "sqlite_sessions.db"
        CallStorageEngine(db_path=db_file)
        store = SharedSQLiteSessionStore(db_path=db_file)

        conn = store._get_connection()
        try:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(mode).lower() == "wal"
        finally:
            conn.close()

        assert store.get("missing_id") is None
        s1 = UnifiedSession(session_id="s1")
        s1.add_user_message("hello")
        store.save(s1)
        assert store.count() == 1
        assert store.get_all_ids() == ["s1"]
        loaded = store.get("s1")
        assert loaded is not None and loaded.session_id == "s1"

        assert store.delete("s1") is True
        assert store.delete("s1") is False

        s_old = UnifiedSession(session_id="s_old")
        s_old.last_active = time.time() - 1000
        store.save(s_old)
        assert store.cleanup_expired(ttl_seconds=10) == 1
        store.save(UnifiedSession(session_id="s2"))
        store.clear()
        assert store.count() == 0

    def test_connection_failure_and_pragma_failure_close_safely(self, tmp_path: Path):
        store = SharedSQLiteSessionStore(db_path=tmp_path / "nonexistent_dir" / "bad.db")
        with pytest.raises(SessionStoreUnavailableError):
            store.get("any")

        bad_conn = MagicMock()
        bad_conn.execute.side_effect = sqlite3.OperationalError("disk I/O error on PRAGMA")
        store2 = SharedSQLiteSessionStore(db_path=tmp_path / "pragma_fail.db")
        with patch("sqlite3.connect", return_value=bad_conn):
            with pytest.raises(SessionStoreUnavailableError):
                store2._get_connection()
        bad_conn.close.assert_called_once()

    def test_all_sqlite_operations_raise_and_close_connection_on_error(self, tmp_path: Path):
        db_file = tmp_path / "broken_ops.db"
        CallStorageEngine(db_path=db_file)
        # Drop active_sessions table so every query fails with OperationalError
        raw_conn = sqlite3.connect(str(db_file))
        with raw_conn:
            raw_conn.execute("DROP TABLE active_sessions;")
        raw_conn.close()

        store = SharedSQLiteSessionStore(db_path=db_file)
        closed_tracker = []
        orig_connect = sqlite3.connect

        def _tracked_connect(*args, **kwargs):
            real_conn = orig_connect(*args, **kwargs)

            class _ProxyConn:
                def __getattr__(self, item):
                    return getattr(real_conn, item)

                def __enter__(self):
                    return real_conn.__enter__()

                def __exit__(self, *exc_args):
                    return real_conn.__exit__(*exc_args)

                def close(self):
                    closed_tracker.append(True)
                    return real_conn.close()

            return _ProxyConn()

        with patch("sqlite3.connect", side_effect=_tracked_connect):
            with pytest.raises(SessionStoreUnavailableError):
                store.get("x")
            with pytest.raises(SessionStoreUnavailableError):
                store.save(UnifiedSession(session_id="x"))
            with pytest.raises(SessionStoreUnavailableError):
                store.delete("x")
            with pytest.raises(SessionStoreUnavailableError):
                store.cleanup_expired(60.0)
            with pytest.raises(SessionStoreUnavailableError):
                store.count()
            with pytest.raises(SessionStoreUnavailableError):
                store.get_all_ids()
            with pytest.raises(SessionStoreUnavailableError):
                store.clear()

        assert len(closed_tracker) == 7
        assert store.is_degraded is True


class TestCreateSessionStoreFactory:
    def test_invalid_backend_rejected(self):
        with pytest.raises(ValueError):
            create_session_store(backend="postgres", environment="development")

    @pytest.mark.parametrize("bad_env", ["", "prod", "live", "stage"])
    def test_unrecognized_environment_fails_closed(self, bad_env: str):
        with pytest.raises(ValueError):
            create_session_store(backend="memory", environment=bad_env)

    @pytest.mark.parametrize("env", ["production", "staging"])
    @pytest.mark.parametrize("bad_backend", ["memory", "sqlite"])
    def test_prod_and_staging_reject_non_redis_backend(self, env: str, bad_backend: str):
        with pytest.raises(ValueError):
            create_session_store(backend=bad_backend, environment=env, redis_url="redis://127.0.0.1:6379/0")

    @pytest.mark.parametrize("env", ["production", "staging"])
    def test_prod_and_staging_require_non_empty_redis_url(self, env: str):
        with pytest.raises(ValueError):
            create_session_store(backend="redis", environment=env, redis_url="")

    @pytest.mark.parametrize("env", ["production", "staging"])
    def test_redis_ping_failure_raises_never_falls_back_to_memory(self, env: str):
        failing_client = MagicMock()
        failing_client.ping.side_effect = ConnectionError("redis unreachable")
        with patch("redis.ConnectionPool.from_url"), patch("redis.Redis", return_value=failing_client):
            with pytest.raises(SessionStoreUnavailableError):
                create_session_store(backend="redis", environment=env, redis_url="redis://127.0.0.1:6379/0")

    def test_redis_ping_false_raises_even_in_development(self):
        client = MagicMock()
        client.ping.return_value = False
        with patch("redis.ConnectionPool.from_url"), patch("redis.Redis", return_value=client):
            with pytest.raises(SessionStoreUnavailableError):
                create_session_store(backend="redis", environment="development", redis_url="redis://127.0.0.1:6379/0")

    def test_factory_does_not_implicitly_pick_redis_when_redis_url_exists(self):
        with patch.object(settings, "ENVIRONMENT", "development"), patch.object(
            settings, "SESSION_STORE_BACKEND", "memory"
        ), patch.object(settings, "REDIS_URL", "redis://127.0.0.1:6379/0"):
            store = create_session_store()
            assert isinstance(store, InMemoryTTLSessionStore)

    def test_dev_and_test_support_memory_and_sqlite(self, tmp_path: Path):
        mem = create_session_store(backend="memory", environment="development", max_size=50)
        assert isinstance(mem, InMemoryTTLSessionStore)

        db_file = tmp_path / "factory.db"
        CallStorageEngine(db_path=db_file)
        sq = create_session_store(backend="sqlite", environment="test", db_path=db_file)
        assert isinstance(sq, SharedSQLiteSessionStore)

    @pytest.mark.parametrize("env", ["production", "staging"])
    def test_prod_and_staging_succeed_when_redis_healthy(self, env: str):
        ok_client = MagicMock()
        ok_client.ping.return_value = True
        with patch("redis.ConnectionPool.from_url"), patch("redis.Redis", return_value=ok_client):
            store = create_session_store(backend="redis", environment=env, redis_url="redis://127.0.0.1:6379/0")
            assert isinstance(store, RedisSessionStore)
            assert store.is_degraded is False
