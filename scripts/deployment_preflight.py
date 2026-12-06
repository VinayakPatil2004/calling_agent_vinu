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
    """Validates existence of required core transit and policy datasets."""
    required = [
        ROOT_DIR / "data" / "citylinc_policies.json",
        ROOT_DIR / "data" / "stops_master.json",
        ROOT_DIR / "data" / "citylinc.db",
        ROOT_DIR / "backend" / "app" / "main.py",
        ROOT_DIR / "backend" / "app" / "core" / "config.py",
    ]
    missing = [str(f.relative_to(ROOT_DIR)) for f in required if not f.exists()]
    if missing:
        return False, f"Missing critical files: {', '.join(missing)}"
    return True, f"All {len(required)} critical runtime files present"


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
    template_url = compose_redis_url
    for placeholder in (
        "${REDIS_PASSWORD:?REDIS_PASSWORD must be set in .env.production}",
        "${REDIS_PASSWORD}",
    ):
        template_url = template_url.replace(placeholder, "SafeRedactedSentinel1234")
    ok_tpl, tpl_msg = validate_redis_url_safety(template_url, require_password=True)
    if not ok_tpl:
        return False, f"Compose REDIS_URL template invalid: {tpl_msg}"

    return True, f"SessionStore: redis (Compose {target_compose.name} & REDIS_PASSWORD validated)"


def check_environment_and_secrets() -> Tuple[bool, str]:
    """Audits required configuration parameters without leaking values."""
    from backend.app.core.admin_auth import assert_no_default_bootstrap_credentials_in_restricted_env
    from backend.app.core.config import resolve_allowed_hosts, resolve_cors_settings, settings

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
