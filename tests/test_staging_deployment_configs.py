"""
Staging Deployment Configuration & SQLite Online Backup Tests.

Verifies:
- `deploy/nginx/citylinc.conf` defines a dedicated buffered-free SSE location for
  `/api/admin/bookings/stream` with 300s timeouts and preserves WebSocket settings.
- `docker-compose.staging.yml` builds `Dockerfile.prod`, binds strictly to loopback,
  runs `UVICORN_WORKERS=1`, sets `PASS_BOOKING_ENABLED` default `false`, disables
  unintentional Postgres mirroring, and isolates volumes/networks.
- `scripts/sqlite_backup_restore.py` performs a WAL-safe online `.backup()` and verifies
  `PRAGMA integrity_check`, `PRAGMA foreign_key_check`, and `pass_*` tables cleanly.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from backend.app.core.config import ROOT_DIR
from backend.app.database.call_storage import CallStorageEngine
from scripts.sqlite_backup_restore import online_backup, verify_sqlite_database


def test_nginx_sse_location_and_websocket_directives_present():
    nginx_conf = (ROOT_DIR / "deploy" / "nginx" / "citylinc.conf").read_text(encoding="utf-8")

    # Dedicated SSE location must exist and disable proxy buffering/caching cleanly
    m_sse = re.search(
        r"location\s*=\s*/api/admin/bookings/stream\s*\{(?P<body>[^}]*)\}",
        nginx_conf,
        re.DOTALL,
    )
    assert m_sse is not None, "Missing dedicated Nginx location = /api/admin/bookings/stream block."
    sse_body = m_sse.group("body")
    assert "proxy_buffering off;" in sse_body
    assert "proxy_cache off;" in sse_body
    assert "proxy_read_timeout 300s;" in sse_body
    assert "proxy_send_timeout 300s;" in sse_body
    assert "proxy_pass http://127.0.0.1:8000;" in sse_body
    assert "gzip off;" in sse_body

    # Existing WebSocket block remains intact
    m_ws = re.search(
        r"location\s*~\s*\^/\(api/telephony/exotel/stream\|ws/\)\s*\{(?P<body>[^}]*)\}",
        nginx_conf,
        re.DOTALL,
    )
    assert m_ws is not None, "WebSocket proxy block missing from deploy/nginx/citylinc.conf."
    ws_body = m_ws.group("body")
    assert "proxy_buffering off;" in ws_body
    assert "proxy_read_timeout 300s;" in ws_body
    assert "Upgrade $http_upgrade;" in ws_body


def test_staging_compose_uses_prod_dockerfile_single_worker_and_loopback_binding():
    compose = yaml.safe_load((ROOT_DIR / "docker-compose.staging.yml").read_text(encoding="utf-8"))
    backend = compose["services"]["citylinc-backend"]
    redis_svc = compose["services"]["citylinc-redis"]

    assert backend["build"]["dockerfile"] == "Dockerfile.prod"
    ports = backend.get("ports") or []
    assert len(ports) == 1
    assert str(ports[0]).startswith("127.0.0.1:"), f"Staging backend must bind loopback only, got: {ports}"
    assert "ports" not in redis_svc
    assert "healthcheck" in backend
    assert (backend.get("deploy") or {}).get("resources", {}).get("limits", {}).get("memory")

    env_map = {}
    for entry in backend.get("environment") or []:
        if isinstance(entry, str) and "=" in entry:
            k, v = entry.split("=", 1)
            env_map[k] = v

    assert env_map["ENVIRONMENT"] == "staging"
    assert env_map["UVICORN_WORKERS"] == "1"
    assert env_map["DATABASE_URL"] == ""
    assert "PASS_BOOKING_ENABLED" in env_map and "false" in env_map["PASS_BOOKING_ENABLED"]
    assert "WEBHOOK_AUTH_REQUIRED" in env_map
    assert "VOICELINK_AUTH_TOKEN" in env_map

    # Dedicated staging volume isolation (no prod volumes)
    vols = set((compose.get("volumes") or {}).keys())
    assert {"redis_staging_data", "sqlite_staging_data", "tts_staging_cache", "audio_staging_cache", "app_staging_logs"}.issubset(vols)
    assert all("prod" not in v for v in vols)


def test_sqlite_wal_online_backup_and_verification_tool(tmp_path: Path, monkeypatch):
    import pytest
    from backend.app.services.pass_booking_service import BusPassBookingService

    src_db = tmp_path / "staging_source.db"
    engine = CallStorageEngine(db_path=src_db)
    engine._ensure_db_initialized()
    svc = BusPassBookingService(storage=engine)
    svc.create_center(
        code="BAK_CBS",
        name="Backup Center",
        address="Addr",
        open_time="09:00",
        close_time="17:00",
        working_days=[0, 1, 2],
        slot_duration_minutes=30,
        default_slot_capacity=10,
    )

    dest_db = tmp_path / "backups" / "staging_backup.db"

    # 1 & 5. Dry-run never creates or modifies destination
    dry_res = online_backup(src_db, dest_db, dry_run=True)
    assert dry_res["dry_run"] is True
    assert not dest_db.exists()

    # 6. Source == destination rejected
    with pytest.raises(ValueError, match="distinct"):
        online_backup(src_db, src_db)

    # 1 & 8. Non-existing destination: WAL-mode source backup succeeds & passes integrity
    bak_res = online_backup(src_db, dest_db, dry_run=False)
    assert bak_res["integrity"] == "ok"
    assert bak_res["foreign_key_violations"] == 0
    assert bak_res["table_counts"]["pass_centers"] == 1

    verify_res = verify_sqlite_database(dest_db)
    assert verify_res["integrity"] == "ok"
    assert verify_res["table_counts"]["pass_centers"] == 1

    # 2 & 3. Existing destination fails by default and bytes remain completely unchanged
    sentinel_db = tmp_path / "backups" / "existing_sentinel.db"
    sentinel_bytes = b"EXISTING_BACKUP_DO_NOT_OVERWRITE_BYTES"
    sentinel_db.write_bytes(sentinel_bytes)

    dry_existing = online_backup(src_db, sentinel_db, dry_run=True)
    assert dry_existing["dry_run"] is True
    assert sentinel_db.read_bytes() == sentinel_bytes

    with pytest.raises(FileExistsError):
        online_backup(src_db, sentinel_db)
    assert sentinel_db.read_bytes() == sentinel_bytes

    # 4. Explicit overwrite=True replaces destination safely
    ow_res = online_backup(src_db, sentinel_db, overwrite=True)
    assert ow_res["integrity"] == "ok"
    assert ow_res["table_counts"]["pass_centers"] == 1

    # 4b. CLI --overwrite flag also enforces default refusal then permits replacement
    from scripts.sqlite_backup_restore import main as backup_cli_main

    cli_dest = tmp_path / "backups" / "cli_dest.db"
    assert backup_cli_main(["backup", "--source", str(src_db), "--dest", str(cli_dest)]) == 0
    with pytest.raises(FileExistsError):
        backup_cli_main(["backup", "--source", str(src_db), "--dest", str(cli_dest)])
    assert backup_cli_main(["backup", "--source", str(src_db), "--dest", str(cli_dest), "--overwrite"]) == 0

    # 7. Failure during backup cleans up temp files and leaves no partial final backup
    from unittest.mock import patch

    partial_dest = tmp_path / "backups" / "failed_backup.db"
    with patch(
        "scripts.sqlite_backup_restore.verify_sqlite_database",
        side_effect=RuntimeError("simulated_verification_failure"),
    ):
        with pytest.raises(RuntimeError, match="simulated_verification_failure"):
            online_backup(src_db, partial_dest)
    assert not partial_dest.exists()
    leftovers = list((tmp_path / "backups").glob("failed_backup.db.tmp.*"))
    assert leftovers == []
