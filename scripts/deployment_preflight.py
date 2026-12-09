#!/usr/bin/env python3
"""
CityLinc Voice Agent - Production Deployment Preflight Validator.
Validates environment configuration, dependency availability, dataset integrity,
and operational boundaries prior to any deployment.
Complies with Gate 4 Phase 4H directives:
- Does NOT print secrets or unmasked tokens.
- Does NOT perform automatic deployment.
- Exits with code 0 on SUCCESS, non-zero on FAILURE.
"""

import os
import sys
import shutil
import socket
from pathlib import Path
from typing import Dict, List, Tuple

# Base repository root
ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))


def check_git_state() -> Tuple[bool, str]:
    """Inspects Git repository state without network calls."""
    git_dir = ROOT_DIR / ".git"
    if not git_dir.exists():
        return False, "Not a valid git repository (.git missing)"
    return True, "Git repository verified"


def check_required_files() -> Tuple[bool, str]:
    """Validates existence of required core transit, policy datasets, and configured SQLite storage path."""
    from backend.app.core.config import settings, validate_sqlite_storage_path

    required = [
        ROOT_DIR / "data" / "citylinc_policies.json",
        ROOT_DIR / "data" / "stops_master.json",
        ROOT_DIR / "data" / "raw" / "routes" / "all_routes_stops.json",
        ROOT_DIR / "data" / "raw" / "timetables" / "citylinc_timetables.json",
        ROOT_DIR / "backend" / "app" / "main.py",
        ROOT_DIR / "backend" / "app" / "core" / "config.py",
    ]
    missing = [str(f.relative_to(ROOT_DIR)) for f in required if not f.exists()]
    if missing:
        return False, f"Missing critical files: {', '.join(missing)}"

    db_path = Path(settings.CALL_RECORDS_DB_PATH)
    db_norm = str(db_path).replace("\\", "/")
    if db_norm.startswith("/app/data/sqlite") and not Path("/app").exists():
        # Host preflight prior to container boot: verify Compose/Dockerfile volume alignment
        prod_compose = (ROOT_DIR / "docker-compose.prod.yml").read_text(encoding="utf-8")
        prod_dockerfile = (ROOT_DIR / "Dockerfile.prod").read_text(encoding="utf-8")
        if ":/app/data/sqlite" not in prod_compose or "/app/data/sqlite" not in prod_dockerfile:
            return False, "Container SQLite mount /app/data/sqlite missing from docker-compose.prod.yml or Dockerfile.prod."
        storage_note = f"container SQLite target={db_norm} (Docker named volume aligned)"
    else:
        try:
            validate_sqlite_storage_path(db_path, require_existing=settings.SQLITE_REQUIRE_EXISTING_DB)
        except Exception as exc:
            return False, f"SQLite storage path validation failed: {exc}"
        storage_note = f"SQLite storage validated ({db_path.name})"

    return True, f"All {len(required)} critical runtime files present; {storage_note}"


def check_disk_space(min_free_mb: int = 500) -> Tuple[bool, str]:
    """Validates available disk space on the application partition."""
    try:
        total, used, free = shutil.disk_usage(ROOT_DIR)
        free_mb = free // (1024 * 1024)
        if free_mb < min_free_mb:
            return False, f"Low disk space: {free_mb} MB available (min: {min_free_mb} MB)"
        return True, f"Disk space OK: {free_mb} MB available"
    except Exception as e:
        return False, f"Disk space check failed: {e}"


def check_port_availability(port: int = 8000) -> Tuple[bool, str]:
    """Checks if the intended application port is bound or available."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            result = s.connect_ex(("127.0.0.1", port))
            if result == 0:
                return True, f"Port {port} is currently bound (active server or daemon)"
            return True, f"Port {port} is free and available for binding"
    except Exception as e:
        return False, f"Port check error: {e}"


def _parse_compose_backend_env(compose_path: Path) -> Dict[str, str]:
    """Safely extracts backend service environment key/value pairs from a Docker Compose YAML."""
    import yaml

    data = yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
    services = data.get("services") or {}
    backend_svc = services.get("citylinc-backend") or {}
    env_cfg = backend_svc.get("environment") or {}
    parsed: Dict[str, str] = {}
    if isinstance(env_cfg, dict):
        for k, v in env_cfg.items():
            parsed[str(k)] = "" if v is None else str(v)
    elif isinstance(env_cfg, list):
        for item in env_cfg:
            if isinstance(item, str) and "=" in item:
                k, v = item.split("=", 1)
                parsed[k.strip()] = v.strip()
    return parsed


def check_redis_and_session_config(
    compose_file: Optional[Path] = None,
    env_file: Optional[Path] = None,
) -> Tuple[bool, str]:
    """
    Validates Redis and session store configuration for production/staging without exposing secrets.
    Supports both container runtime (explicit REDIS_URL) and host preflight (Compose-injected REDIS_URL).
    """
    from dotenv import dotenv_values
    from backend.app.core.config import (
        settings,
        validate_redis_password_safety,
        validate_redis_url_safety,
    )

    env_norm = (settings.ENVIRONMENT or "").strip().lower()
    if env_norm not in ("production", "staging"):
        backend_val = (settings.SESSION_STORE_BACKEND or "").strip().lower()
        if backend_val not in ("redis", "sqlite", "memory"):
            return False, f"Invalid SESSION_STORE_BACKEND '{backend_val}'."
        if backend_val == "redis" or (settings.REDIS_URL or "").strip():
            ok_u, err_u = validate_redis_url_safety(settings.REDIS_URL, require_password=False)
            if settings.REDIS_URL and not ok_u:
                return False, err_u
        return True, f"SessionStore: {backend_val} ({env_norm})"

    # Restricted environments (production / staging) MUST explicitly select Redis
    backend_val = (settings.SESSION_STORE_BACKEND or "").strip().lower()
    if backend_val != "redis":
        return (
            False,
            f"{env_norm.title()} requires SESSION_STORE_BACKEND='redis' (got '{backend_val or 'unset'}').",
        )

    host_redis_url = (settings.REDIS_URL or "").strip()
    host_redis_pw = os.getenv("REDIS_PASSWORD", "").strip()

    if host_redis_url:
        ok_url, url_msg = validate_redis_url_safety(host_redis_url, require_password=True)
        if not ok_url:
            return False, url_msg
        if host_redis_pw:
            ok_pw, pw_msg = validate_redis_password_safety(host_redis_pw)
            if not ok_pw:
                return False, pw_msg
        return True, "SessionStore: redis (REDIS_URL validated safely)"

    # Host-mode preflight: REDIS_URL may be injected inside the Compose container from REDIS_PASSWORD
    default_compose = ROOT_DIR / (
        "docker-compose.prod.yml" if env_norm == "production" else "docker-compose.staging.yml"
    )
    target_compose = compose_file or default_compose
    if not target_compose.exists():
        return (
            False,
            f"REDIS_URL is empty and Compose file missing ({target_compose.name}); cannot resolve Redis config.",
        )

    try:
        import yaml

        compose_data = yaml.safe_load(target_compose.read_text(encoding="utf-8")) or {}
        compose_env = _parse_compose_backend_env(target_compose)
        redis_svc = (compose_data.get("services") or {}).get("citylinc-redis") or {}
        redis_cmd = str(redis_svc.get("command") or "")
        if "--requirepass" not in redis_cmd:
            return False, f"{target_compose.name} citylinc-redis must require password authentication (--requirepass)."
        if redis_svc.get("ports"):
            return False, f"{target_compose.name} citylinc-redis must not bind public host ports in restricted mode."
    except Exception as exc:
        return False, f"Failed parsing Compose config {target_compose.name}: {exc}"

    if compose_env.get("SESSION_STORE_BACKEND", "").strip().lower() != "redis":
        return (
            False,
            f"{target_compose.name} must explicitly set SESSION_STORE_BACKEND=redis.",
        )

    compose_redis_url = (compose_env.get("REDIS_URL") or "").strip()
    if not compose_redis_url:
        return False, f"{target_compose.name} does not inject REDIS_URL."

    # Resolve REDIS_PASSWORD from host env or .env.<env> file without exposing value
    effective_pw = host_redis_pw
    if not effective_pw:
        default_env_file = ROOT_DIR / (".env.production" if env_norm == "production" else ".env.staging")
        target_env_file = env_file or default_env_file
        if target_env_file.exists():
            parsed_env = dotenv_values(target_env_file)
            effective_pw = (parsed_env.get("REDIS_PASSWORD") or "").strip()

    if not effective_pw:
        return False, "Missing REDIS_URL and REDIS_PASSWORD for production/staging Redis configuration."

    ok_pw, pw_msg = validate_redis_password_safety(effective_pw)
    if not ok_pw:
        return False, pw_msg

    # Validate Compose URL template safely by substituting a redacted URL-safe sentinel
    import re
    template_url = re.sub(
        r"\$\{REDIS_PASSWORD(?::\?[^}]*)?\}",
        "SafeRedactedSentinel1234",
        compose_redis_url,
    )
    ok_tpl, tpl_msg = validate_redis_url_safety(template_url, require_password=True)
    if not ok_tpl:
        return False, f"Compose REDIS_URL template invalid: {tpl_msg}"

    return True, f"SessionStore: redis (Compose {target_compose.name} & REDIS_PASSWORD validated)"


def check_postgres_and_replication_config(
    database_url: Optional[str] = None,
    *,
    check_connectivity: Optional[bool] = None,
    timeout_seconds: float = 3.0,
) -> Tuple[bool, str]:
    """
    Validates optional PostgreSQL replication config and driver compatibility without
    exposing credentials. Explicitly distinguishes authoritative SQLite storage from
    optional best-effort Postgres write replication, and never claims live Postgres
    connectivity/schema is verified without an executed SELECT 1 probe.
    """
    import importlib.util
    from urllib.parse import urlsplit
    from backend.app.core.config import settings
    from backend.app.database.call_storage import _resolve_sqlalchemy_postgres_url

    raw_url = (settings.DATABASE_URL if database_url is None else (database_url or "")).strip()
    require_pg = os.getenv("POSTGRES_REQUIRED", "false").strip().lower() == "true"

    if not raw_url:
        if require_pg:
            return False, "POSTGRES_REQUIRED=true but DATABASE_URL is unset."
        return True, "PostgreSQL replication: UNSET (optional best-effort replication; SQLite is authoritative)"

    if "[YOUR-PASSWORD]" in raw_url:
        return False, "DATABASE_URL contains unresolved [YOUR-PASSWORD] placeholder."

    if any(ch.isspace() for ch in raw_url):
        return False, "DATABASE_URL contains invalid whitespace."

    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return False, "DATABASE_URL could not be safely parsed."

    allowed_schemes = ("postgres", "postgresql", "postgresql+psycopg2", "postgresql+psycopg")
    if parsed.scheme not in allowed_schemes:
        return False, f"DATABASE_URL scheme '{parsed.scheme or 'unset'}' is not a PostgreSQL URL."
    if not parsed.hostname:
        return False, "DATABASE_URL must specify a non-empty hostname."

    port_suffix = f":{parsed.port}" if parsed.port else ""
    redacted_target = f"{parsed.scheme}://{parsed.hostname}{port_suffix}{parsed.path or ''}"

    if importlib.util.find_spec("sqlalchemy") is None:
        return False, "SQLAlchemy package is missing for PostgreSQL replication."

    has_psycopg3 = importlib.util.find_spec("psycopg") is not None
    has_psycopg2 = importlib.util.find_spec("psycopg2") is not None
    if not has_psycopg3 and not has_psycopg2:
        return False, "PostgreSQL driver missing: neither psycopg nor psycopg2 is installed."

    resolved_url = _resolve_sqlalchemy_postgres_url(raw_url)
    driver_label = "psycopg" if "psycopg2" not in resolved_url and has_psycopg3 else "psycopg2"

    run_live_probe = (
        os.getenv("PREFLIGHT_CHECK_DB_CONNECTIVITY", "false").strip().lower() == "true"
        if check_connectivity is None
        else bool(check_connectivity)
    )
    if not run_live_probe:
        return (
            True,
            f"PostgreSQL replication: CONFIGURED (SQLite authoritative; driver={driver_label}; "
            f"target={redacted_target}; live connectivity & schema NOT VERIFIED)",
        )

    try:
        from sqlalchemy import create_engine, text

        eng = create_engine(
            resolved_url,
            pool_pre_ping=True,
            connect_args={"connect_timeout": max(1, int(timeout_seconds))},
        )
        try:
            with eng.connect() as conn:
                val = conn.execute(text("SELECT 1")).scalar()
                if val != 1:
                    return False, f"PostgreSQL probe returned unexpected scalar for {redacted_target}."
        finally:
            eng.dispose()
    except Exception as exc:
        return (
            False,
            f"PostgreSQL live connectivity probe failed for {redacted_target} ({type(exc).__name__}).",
        )

    return (
        True,
        f"PostgreSQL replication: SELECT 1 verified (SQLite authoritative; driver={driver_label}; "
        f"target={redacted_target}; table schema sync remains best-effort)",
    )


def check_environment_and_secrets() -> Tuple[bool, str]:
    """Audits required configuration parameters without leaking values."""
    from backend.app.core.admin_auth import assert_no_default_bootstrap_credentials_in_restricted_env
    from backend.app.core.config import (
        resolve_allowed_hosts,
        resolve_cors_settings,
        settings,
        validate_webhook_auth_token,
    )

    checks = []
    # 1. Supported languages
    if not settings.SUPPORTED_LANGUAGES or "mr-IN" not in settings.SUPPORTED_LANGUAGES:
        return False, "Marathi (mr-IN) must be configured in SUPPORTED_LANGUAGES"
    
    # 2. Secret presence (masking values)
    has_sarvam = bool(settings.SARVAM_API_KEY and len(settings.SARVAM_API_KEY.strip()) > 5)
    checks.append(f"Sarvam API Key: {'CONFIGURED' if has_sarvam else 'UNSET'}")

    has_admin_key = bool(settings.POLICY_ADMIN_API_KEY and len(settings.POLICY_ADMIN_API_KEY.strip()) >= 16)
    if settings.ENVIRONMENT in ("production", "staging") and not has_admin_key:
        return False, "POLICY_ADMIN_API_KEY must be >= 16 characters in production/staging"
    checks.append("Policy Admin Key: CONFIGURED (length >= 16)")

    if not settings.is_valid_environment:
        return False, f"Unrecognized ENVIRONMENT '{settings.ENVIRONMENT}'"
    jwt_err = settings.admin_jwt_secret_validation_error
    if jwt_err:
        return False, f"ADMIN_JWT_SECRET invalid ({jwt_err}; minimum {settings.ADMIN_JWT_MIN_LENGTH} random chars required)"
    checks.append(f"Admin JWT Secret: CONFIGURED (length >= {settings.ADMIN_JWT_MIN_LENGTH})")

    if settings.ENVIRONMENT in ("production", "staging"):
        try:
            resolve_cors_settings(settings.ENVIRONMENT, list(settings.ALLOWED_ORIGINS))
            resolve_allowed_hosts(settings.ENVIRONMENT, list(settings.ALLOWED_HOSTS))
            assert_no_default_bootstrap_credentials_in_restricted_env()
        except ValueError as exc:
            return False, str(exc)
        checks.append("CORS/Hosts & Bootstrap Credential Gate: PASSED")

    ok_redis, redis_details = check_redis_and_session_config()
    if not ok_redis:
        return False, redis_details
    checks.append(redis_details)

    # 2b. Webhook Authentication (fail-closed in production and staging)
    wh_token = settings.effective_voicelink_auth_token
    if settings.ENVIRONMENT == "staging":
        if not settings.WEBHOOK_AUTH_REQUIRED:
            return False, "Staging requires WEBHOOK_AUTH_REQUIRED=true."
        ok_wh, wh_msg = validate_webhook_auth_token(wh_token)
        if not ok_wh:
            return False, f"Telephony webhook auth invalid for staging: {wh_msg}"
        checks.append("Webhook Auth: CONFIGURED (fail-closed staging)")
    elif settings.ENVIRONMENT == "production" and settings.WEBHOOK_AUTH_REQUIRED:
        ok_wh, wh_msg = validate_webhook_auth_token(wh_token)
        if not ok_wh:
            return False, f"Telephony webhook auth invalid: {wh_msg}"
        checks.append("Webhook Auth: CONFIGURED (fail-closed production)")
    elif wh_token:
        ok_wh, wh_msg = validate_webhook_auth_token(wh_token)
        if not ok_wh and settings.WEBHOOK_AUTH_REQUIRED:
            return False, f"Telephony webhook auth invalid: {wh_msg}"
        checks.append("Webhook Auth: CONFIGURED")
    else:
        checks.append("Webhook Auth: UNSET (non-prod open mode)")

    # 2c. Authoritative SQLite vs Optional PostgreSQL Replication Config
    ok_pg, pg_details = check_postgres_and_replication_config()
    if not ok_pg:
        return False, pg_details
    checks.append(pg_details)

    # 3. Call Restrictions
    daily_limit = settings.MAX_CONNECTED_CALLS_PER_DAY
    max_duration = settings.MAX_CALL_DURATION_SECONDS
    checks.append(f"Call Limits: {daily_limit}/day, {max_duration}s watchdog")

    return True, "; ".join(checks)


def check_dataset_integrity() -> Tuple[bool, str]:
    """Validates that GTFS datasets and policy records parse without corruption."""
    from backend.app.services.citylinc_knowledge import knowledge_service
    from backend.app.services.hybrid_policy_engine import hybrid_policy_engine

    routes_count = len(knowledge_service.routes_by_id)
    timetables_count = len(knowledge_service.timetables)
    stations_count = len(knowledge_service.unique_station_ids)
    policies_count = len(hybrid_policy_engine.policies)

    if routes_count < 100 or timetables_count < 1000 or stations_count < 500:
        return False, f"GTFS dataset undersized: {routes_count} routes, {timetables_count} trips, {stations_count} stations"

    if policies_count < 10:
        return False, f"Policy catalog undersized: {policies_count} policies loaded"

    return True, f"Datasets verified: {routes_count} routes, {timetables_count} timetables, {stations_count} stations, {policies_count} policies"


def run_all_preflight_checks() -> bool:
    """Executes all preflight validations and outputs formatted summary."""
    print("=" * 70)
    print(" CITYLINC VOICE AGENT - PRE-DEPLOYMENT PREFLIGHT AUDIT (GATE 4)")
    print("=" * 70)

    stages = [
        ("Git Repository State", check_git_state),
        ("Critical Files Check", check_required_files),
        ("Partition Disk Space", check_disk_space),
        ("Network Port Verification", check_port_availability),
        ("Environment & Secret Gates", check_environment_and_secrets),
        ("Database & Replication", check_postgres_and_replication_config),
        ("Transit & Policy Datasets", check_dataset_integrity),
    ]

    all_passed = True
    for name, func in stages:
        passed, details = func()
        status_str = "[PASS]" if passed else "[FAIL]"
        print(f" {status_str} {name:<28} : {details}")
        if not passed:
            all_passed = False

    print("=" * 70)
    if all_passed:
        print(" PREFLIGHT RESULT: ALL VALIDATIONS PASSED. APPLICATION IS DEPLOYABLE.")
        print(" NOTE: Live production deployment requires explicit Human SRE Sign-off.")
    else:
        print(" PREFLIGHT RESULT: ONE OR MORE AUDITS FAILED. DEPLOYMENT BLOCKED.")
    print("=" * 70)
    return all_passed


if __name__ == "__main__":
    success = run_all_preflight_checks()
    sys.exit(0 if success else 1)
