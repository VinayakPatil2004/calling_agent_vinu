#!/usr/bin/env python3
"""
CityLinc WAL-Safe Online SQLite Backup, Verification & Isolated Restore Helper.

Uses Python's native `sqlite3.Connection.backup()` API so live WAL-mode databases
can be snapshotted safely without copying uncheckpointed WAL pages inconsistently.
Safety defaults:
- `overwrite=False` refuses replacing an existing destination database/backup file.
- Temp file is written and verified (`integrity_check`, `foreign_key_check`, `pass_*`
  tables) before atomic `os.replace()` publish; failed attempts clean up temp artifacts.
- Supports `--dry-run`, `verify`, explicit `--overwrite`, and `--target` selection.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Tuple

REQUIRED_BOOKING_TABLES: Tuple[str, ...] = (
    "pass_centers",
    "pass_slots",
    "pass_bookings",
    "pass_booking_history",
)


def verify_sqlite_database(db_path: Path) -> Dict[str, object]:
    """Runs integrity_check, foreign_key_check, and row-count metadata on required tables."""
    if not db_path.exists():
        raise FileNotFoundError(f"Database file not found: {db_path}")
    if db_path.stat().st_size == 0:
        raise ValueError(f"Database file is 0 bytes: {db_path}")

    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"PRAGMA integrity_check failed: {integrity}")

        fk_violations = conn.execute("PRAGMA foreign_key_check;").fetchall()
        if fk_violations:
            raise RuntimeError(f"PRAGMA foreign_key_check found {len(fk_violations)} violation(s).")

        existing_tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        missing = [t for t in REQUIRED_BOOKING_TABLES if t not in existing_tables]
        if missing:
            raise RuntimeError(f"Missing required Bus Pass tables: {', '.join(missing)}")

        counts = {
            tbl: int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            for tbl in REQUIRED_BOOKING_TABLES
        }
        return {
            "db_path": str(db_path),
            "size_bytes": db_path.stat().st_size,
            "integrity": integrity,
            "foreign_key_violations": 0,
            "table_counts": counts,
        }
    finally:
        conn.close()


def _cleanup_temp_artifacts(tmp_dest: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = tmp_dest if not suffix else tmp_dest.with_name(f"{tmp_dest.name}{suffix}")
        try:
            if candidate.exists():
                candidate.unlink()
        except OSError:
            pass


def online_backup(
    source_db: Path,
    dest_db: Path,
    *,
    dry_run: bool = False,
    overwrite: bool = False,
) -> Dict[str, object]:
    """
    Performs a WAL-safe SQLite online backup to `dest_db` and verifies integrity.
    Refuses overwriting an existing destination file unless `overwrite=True`.
    """
    if not source_db.exists():
        raise FileNotFoundError(f"Source database does not exist: {source_db}")
    if source_db.resolve() == dest_db.resolve():
        raise ValueError("Destination backup path must be distinct from source database.")

    if dry_run:
        return {
            "dry_run": True,
            "source_db": str(source_db),
            "dest_db": str(dest_db),
            "dest_exists": dest_db.exists(),
            "overwrite": bool(overwrite),
        }

    if dest_db.exists() and not overwrite:
        raise FileExistsError(
            f"Destination backup file already exists: {dest_db}. Pass --overwrite / overwrite=True to replace."
        )

    dest_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest_db.with_name(f"{dest_db.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")

    try:
        src_conn = sqlite3.connect(f"{source_db.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0)
        dst_conn = sqlite3.connect(str(tmp_dest), timeout=30.0)
        try:
            with dst_conn:
                src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        verified = verify_sqlite_database(tmp_dest)
        os.replace(tmp_dest, dest_db)
    except BaseException:
        _cleanup_temp_artifacts(tmp_dest)
        raise

    verified["db_path"] = str(dest_db)
    verified["backup_file"] = str(dest_db)
    verified["created_at_utc"] = datetime.now(timezone.utc).isoformat()
    return verified


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CityLinc SQLite WAL-Safe Backup & Verification Tool")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bak = sub.add_parser("backup", help="Create a WAL-safe online backup and verify integrity")
    p_bak.add_argument("--source", required=True, type=Path, help="Source SQLite DB path")
    p_bak.add_argument("--dest", required=True, type=Path, help="Destination backup .db path")
    p_bak.add_argument("--dry-run", action="store_true", help="Print planned action without modifying destination")
    p_bak.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow replacing an existing destination backup file",
    )

    p_ver = sub.add_parser("verify", help="Verify SQLite integrity, foreign keys, and pass_* tables")
    p_ver.add_argument("--target", required=True, type=Path, help="SQLite DB path to verify")

    args = parser.parse_args(argv)
    if args.cmd == "backup":
        res = online_backup(
            args.source,
            args.dest,
            dry_run=args.dry_run,
            overwrite=args.overwrite,
        )
        print(f"[SQLiteBackup] OK: {res}")
        return 0
    if args.cmd == "verify":
        res = verify_sqlite_database(args.target)
        print(f"[SQLiteVerify] OK: {res}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
