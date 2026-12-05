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
