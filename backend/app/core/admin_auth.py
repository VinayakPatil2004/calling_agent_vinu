"""
Admin Authentication, HS256 JWT, Session Validation, 6-Role RBAC, PII Masking & Audit Helpers.
"""
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from backend.app.core.config import settings
from backend.app.core.logging import get_correlation_id
from backend.app.database.call_storage import call_storage
from backend.app.services.phone_normalizer import mask_phone_number, normalize_mobile_number
from backend.app.services.timezone_utils import get_utc_now

logger = logging.getLogger("citylinc.admin_auth")

# Password hashing parameters (stdlib hashlib.scrypt)
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024

# Exact 6 RBAC Roles from specification
ADMIN_ROLES: Tuple[str, ...] = (
    "SUPER_ADMIN",
    "OPERATIONS_MANAGER",
    "COMPLAINT_OFFICER",
    "CALL_REVIEWER",
    "SYSTEM_OPERATOR",
    "AUDITOR_READ_ONLY",
)

ROLE_CATALOG: Dict[str, Dict[str, Any]] = {
    "SUPER_ADMIN": {
        "role": "SUPER_ADMIN",
        "label": "Super Administrator",
        "description": "Full read and write access across all console modules including bookings, user, and RBAC management.",
        "read_modules": [
            "overview", "calls", "complaints", "bookings", "query_intelligence", "analytics",
            "health", "incidents", "knowledge", "users", "audit_logs",
        ],
        "write_modules": [
            "complaints", "bookings", "query_intelligence", "health", "incidents", "users",
        ],
        "permissions": [
            "overview:read", "calls:read", "complaints:read", "complaints:write",
            "bookings:read", "bookings:write",
            "query_intelligence:read", "query_intelligence:write", "analytics:read",
            "health:read", "health:write", "incidents:read", "incidents:write",
            "knowledge:read", "users:read", "users:write", "audit_logs:read",
        ],
    },
    "OPERATIONS_MANAGER": {
        "role": "OPERATIONS_MANAGER",
        "label": "Operations Manager",
        "description": "Read access to all operational modules and audit logs; manage complaints, bookings, query intelligence, and incidents; cannot manage admin users.",
        "read_modules": [
            "overview", "calls", "complaints", "bookings", "query_intelligence", "analytics",
            "health", "incidents", "knowledge", "users", "audit_logs",
        ],
        "write_modules": [
            "complaints", "bookings", "query_intelligence", "incidents",
        ],
        "permissions": [
            "overview:read", "calls:read", "complaints:read", "complaints:write",
            "bookings:read", "bookings:write",
            "query_intelligence:read", "query_intelligence:write", "analytics:read",
            "health:read", "incidents:read", "incidents:write",
            "knowledge:read", "users:read", "audit_logs:read",
        ],
    },
    "COMPLAINT_OFFICER": {
        "role": "COMPLAINT_OFFICER",
        "label": "Complaint Officer",
        "description": "Read overview, calls, analytics, and knowledge; full complaint lifecycle management.",
        "read_modules": [
            "overview", "calls", "complaints", "analytics", "knowledge",
        ],
        "write_modules": ["complaints"],
        "permissions": [
            "overview:read", "calls:read", "complaints:read", "complaints:write",
            "analytics:read", "knowledge:read",
        ],
    },
    "CALL_REVIEWER": {
        "role": "CALL_REVIEWER",
        "label": "Call & Query Reviewer",
        "description": "Read overview, calls, analytics, and knowledge; review and triage Query Intelligence items.",
        "read_modules": [
            "overview", "calls", "query_intelligence", "analytics", "knowledge",
        ],
        "write_modules": ["query_intelligence"],
        "permissions": [
            "overview:read", "calls:read", "query_intelligence:read",
            "query_intelligence:write", "analytics:read", "knowledge:read",
        ],
    },
    "SYSTEM_OPERATOR": {
        "role": "SYSTEM_OPERATOR",
        "label": "System Operator",
        "description": "Read overview, analytics, system health, and knowledge; manage incidents and system health/reload operations.",
        "read_modules": [
            "overview", "analytics", "health", "incidents", "knowledge",
        ],
        "write_modules": ["incidents", "health"],
        "permissions": [
            "overview:read", "analytics:read", "health:read", "health:write",
            "incidents:read", "incidents:write", "knowledge:read",
        ],
    },
    "AUDITOR_READ_ONLY": {
        "role": "AUDITOR_READ_ONLY",
        "label": "Auditor (Read-Only)",
        "description": "Strict read-only GET visibility across all operational modules including bookings, audit logs, and users; all mutations denied with 403.",
        "read_modules": [
            "overview", "calls", "complaints", "bookings", "query_intelligence", "analytics",
            "health", "incidents", "knowledge", "users", "audit_logs",
        ],
        "write_modules": [],
        "permissions": [
            "overview:read", "calls:read", "complaints:read", "bookings:read",
            "query_intelligence:read", "analytics:read", "health:read",
            "incidents:read", "knowledge:read", "users:read", "audit_logs:read",
        ],
    },
}

bearer_scheme = HTTPBearer(auto_error=False)

# PII scrubbing patterns
_MOBILE_TEXT_REGEX = re.compile(
    r"(?<!\d)(?:\+?91[\s\-]?|0)?([6-9]\d{2})(?:[\s\-]?\d){4}[\s\-]?(\d{3})(?!\d)"
)
_EMAIL_TEXT_REGEX = re.compile(
    r"\b([a-zA-Z0-9_.+-])[a-zA-Z0-9_.+-]*@([a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)\b"
)
_SECRET_TEXT_REGEX = re.compile(
    r"(Bearer\s+|api[_\-]?key[\s:=]+|token[\s:=]+|secret[\s:=]+|password[\s:=]+)([a-zA-Z0-9_\-\.!@#$%^&*]{8,})",
    re.IGNORECASE,
)
_SENSITIVE_DETAIL_KEYS = {
    "password",
    "password_hash",
    "new_password",
    "current_password",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "jwt_secret",
    "authorization",
    "api_key",
    "admin_api_key",
}


def get_role_permissions(role: str) -> List[str]:
    entry = ROLE_CATALOG.get(role)
    return list(entry["permissions"]) if entry else []


def hash_password(password: str) -> str:
    """Hashes a plaintext password with stdlib hashlib.scrypt and a 16-byte CSPRNG salt."""
    if not password:
        raise ValueError("Password must not be empty")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=SCRYPT_MAXMEM,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verifies a plaintext password against a stored scrypt hash in constant time."""
    if not password or not stored_hash:
        return False
    try:
        parts = stored_hash.split("$")
        if len(parts) != 6 or parts[0] != "scrypt":
            return False
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected_dk = bytes.fromhex(parts[5])
        actual_dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected_dk),
            maxmem=SCRYPT_MAXMEM,
        )
        return hmac.compare_digest(actual_dk, expected_dk)
    except Exception:
        return False


# Valid scrypt hash generated once at import to ensure constant-time password
# verification work when an unknown username is queried at login.
_DUMMY_SCRYPT_HASH = hash_password("CityLinc-ConstantTime-Dummy-2026!")


def verify_password_constant_time(password: str, stored_hash: Optional[str]) -> bool:
    """
    Verifies password against stored_hash or a valid dummy scrypt hash when user is missing,
    mitigating timing-based username enumeration.
    """
    if not stored_hash:
        verify_password(password or "dummy", _DUMMY_SCRYPT_HASH)
        return False
    return verify_password(password, stored_hash)


def create_access_token(
    user: Dict[str, Any],
    session_id: str,
    expires_minutes: Optional[int] = None,
) -> Tuple[str, str, str]:
    """Creates an HS256 JWT containing sub, username, role, jti, sid, iat, and exp."""
    token_jti = str(uuid.uuid4())
    now = get_utc_now()
    ttl_mins = expires_minutes if expires_minutes is not None else settings.ADMIN_TOKEN_EXPIRE_MINUTES
    exp = now + timedelta(minutes=ttl_mins)

    payload = {
        "sub": user["user_id"],
        "username": user["username"],
        "role": user["role"],
        "jti": token_jti,
        "sid": session_id,
        "iss": "citylinc-admin-console",
        "iat": int(now.timestamp()),
        "nbf": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }
    token = jwt.encode(
        payload,
        settings.effective_admin_jwt_secret,
        algorithm=settings.ADMIN_JWT_ALGORITHM,
    )
    return token, token_jti, exp.isoformat()


def decode_access_token(token: str) -> Dict[str, Any]:
    """Decodes and validates an HS256 JWT, raising 401 on invalid/expired tokens."""
    auth_exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired authentication token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(
            token,
            settings.effective_admin_jwt_secret,
            algorithms=[settings.ADMIN_JWT_ALGORITHM],
            issuer="citylinc-admin-console",
        )
    except JWTError:
        raise auth_exc

    for claim in ("sub", "username", "role", "jti", "sid"):
        if not payload.get(claim):
            raise auth_exc
    return payload


def _is_iso_expired(expires_at: str) -> bool:
    try:
        exp_dt = datetime.fromisoformat(expires_at)
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        return exp_dt <= get_utc_now()
    except Exception:
        return True


async def get_current_admin_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> Dict[str, Any]:
    """
    Validates Bearer JWT, checks non-revoked/non-expired admin_sessions row,
    verifies active admin_users record, updates session last_seen_at,
    and returns a sanitized user dict (without password_hash).
    """
    auth_exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not credentials or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise auth_exc

    payload = decode_access_token(credentials.credentials)
    sid = str(payload["sid"])
    jti = str(payload["jti"])
    sub = str(payload["sub"])

    session = call_storage.get_admin_session(sid, token_jti=jti)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session not found",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if int(session.get("revoked", 0)) != 0 or session.get("user_id") != sub:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been revoked",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if _is_iso_expired(session.get("expires_at", "")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has expired",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = call_storage.get_admin_user_by_id(sub, include_password_hash=False)
    if not user or not user.get("is_active"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account is inactive or missing",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if user.get("role") != payload.get("role"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session role is no longer valid; please re-authenticate",
            headers={"WWW-Authenticate": "Bearer"},
        )

    call_storage.touch_admin_session(sid)

    sanitized = dict(user)
    sanitized.pop("password_hash", None)
    sanitized["session_id"] = sid
    sanitized["token_jti"] = jti
    sanitized["permissions"] = get_role_permissions(sanitized["role"])
    return sanitized


def require_roles(*allowed_roles: str) -> Callable[..., Any]:
    """
    FastAPI dependency enforcing RBAC roles with defense-in-depth:
    - Always denies AUDITOR_READ_ONLY on non-read HTTP methods (POST/PUT/PATCH/DELETE).
    - Denies any authenticated user whose role is not in allowed_roles with 403 Forbidden.
    """
    for role in allowed_roles:
        if role not in ADMIN_ROLES:
            raise ValueError(f"Unknown RBAC role in require_roles: {role}")

    allowed_set = set(allowed_roles)

    async def _role_guard(
        request: Request,
        current_user: Dict[str, Any] = Depends(get_current_admin_user),
    ) -> Dict[str, Any]:
        role = current_user.get("role", "")
        if role == "AUDITOR_READ_ONLY" and request.method.upper() not in ("GET", "HEAD", "OPTIONS"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="AUDITOR_READ_ONLY role is strictly read-only and cannot perform mutations.",
            )
        if role not in allowed_set:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{role}' is not authorized for this resource.",
            )
        return current_user

    return _role_guard


def mask_caller_identifier(raw: Optional[str]) -> str:
    """
    Masks caller phone numbers for admin UI/API responses while preserving
    special tokens ('<anonymous>', 'web_caller') and already-masked identifiers.
    """
    if not raw or not str(raw).strip():
        return "<anonymous>"
    val = str(raw).strip()
    if val.lower() in ("<anonymous>", "anonymous", "web_caller", "<invalid_phone>", "unknown"):
        return val
    if "XXXXXX" in val or "XXXXX" in val:
        return mask_pii_text(val)

    is_valid, normalized, _ = normalize_mobile_number(val)
    if is_valid and normalized:
        return mask_phone_number(normalized)

    if len(val) >= 7 and any(ch.isdigit() for ch in val):
        return mask_phone_number(val)
    return mask_pii_text(val)


def mask_pii_text(text: Optional[str]) -> str:
    """
    Scrubs Indian mobile numbers (including spaced/hyphenated formats), email addresses,
    and Bearer/API tokens from free-form text while leaving the CityLinc landline
    helpline '0253-2570000' untouched.
    """
    if text is None:
        return ""
    if not text:
        return ""
    scrubbed = _MOBILE_TEXT_REGEX.sub(r"+91\1XXXXX\2", text)
    scrubbed = _EMAIL_TEXT_REGEX.sub(r"\1***@\2", scrubbed)
    scrubbed = _SECRET_TEXT_REGEX.sub(r"\1***REDACTED_SECRET***", scrubbed)
    return scrubbed


def sanitize_audit_details(details: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Recursively redacts secrets/passwords/tokens and masks PII in audit log details."""
    if not details or not isinstance(details, dict):
        return {}

    def _clean(val: Any) -> Any:
        if isinstance(val, dict):
            out: Dict[str, Any] = {}
            for k, v in val.items():
                key_str = str(k)
                if key_str.lower() in _SENSITIVE_DETAIL_KEYS:
                    out[key_str] = "***REDACTED***"
                else:
                    out[key_str] = _clean(v)
            return out
        if isinstance(val, list):
            return [_clean(item) for item in val]
        if isinstance(val, str):
            return mask_pii_text(val)
        return val

    return _clean(details)


def _is_trusted_proxy(peer_host: str) -> bool:
    if not peer_host:
        return False
    trusted = getattr(settings, "ADMIN_TRUSTED_PROXY_IPS", []) or []
    if not trusted:
        return False
    if peer_host in trusted:
        return True
    try:
        peer_ip = ipaddress.ip_address(peer_host)
    except ValueError:
        return False
    for entry in trusted:
        try:
            if "/" in entry:
                if peer_ip in ipaddress.ip_network(entry, strict=False):
                    return True
            else:
                if peer_ip == ipaddress.ip_address(entry):
                    return True
        except ValueError:
            continue
    return False


def _normalize_ip_candidate(candidate: str) -> Optional[str]:
    clean = (candidate or "").strip()
    if not clean:
        return None
    try:
        return str(ipaddress.ip_address(clean))
    except ValueError:
        return None


def extract_client_ip(request: Optional[Any]) -> Optional[str]:
    """
    Extracts client IP safely:
    Only inspects X-Forwarded-For / X-Real-IP when the immediate peer IP belongs to
    settings.ADMIN_TRUSTED_PROXY_IPS. Walks X-Forwarded-For right-to-left skipping
    trusted proxy hops so spoofed leading headers are ignored.
    """
    if not request:
        return None
    peer_host = request.client.host if request.client else ""
    if _is_trusted_proxy(peer_host):
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            hops = [part.strip() for part in forwarded.split(",") if part.strip()]
            for hop in reversed(hops):
                norm_hop = _normalize_ip_candidate(hop)
                if not norm_hop:
                    continue
                if not _is_trusted_proxy(norm_hop):
                    return norm_hop
            if hops:
                first_norm = _normalize_ip_candidate(hops[0])
                if first_norm:
                    return first_norm
        real_ip = _normalize_ip_candidate(request.headers.get("X-Real-IP", ""))
        if real_ip:
            return real_ip
    return peer_host or None


def record_admin_audit_log(
    *,
    action: str,
    resource_type: str,
    status_code: int,
    request: Optional[Request] = None,
    actor: Optional[Dict[str, Any]] = None,
    resource_id: Optional[str] = None,
    method: Optional[str] = None,
    path: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> str:
    """Records an append-only audit entry with sanitized details and correlation ID."""
    req_method = method or (request.method if request else "INTERNAL")
    req_path = path or (request.url.path if request else "/internal")
    corr_id = get_correlation_id() or (request.headers.get("X-Correlation-ID", "") if request else "")
    ip_addr = extract_client_ip(request)
    safe_details = sanitize_audit_details(details)

    return call_storage.append_audit_log(
        action=action,
        resource_type=resource_type,
        method=req_method,
        path=req_path,
        status_code=status_code,
        actor_user_id=actor.get("user_id") if actor else None,
        actor_username=actor.get("username") if actor else None,
        actor_role=actor.get("role") if actor else None,
        resource_id=resource_id,
        ip_address=ip_addr,
        correlation_id=corr_id or None,
        details=safe_details,
    )


DEFAULT_NONPROD_BOOTSTRAP_PASSWORD = "CityLinc@Admin2026!"


def detect_default_bootstrap_credential_users() -> List[str]:
    """
    Scans active admin accounts and returns usernames whose stored password hash
    still matches the non-production default bootstrap password (M-04).
    """
    active_users = call_storage.list_admin_users(is_active=True, limit=200).get("items", [])
    offenders: List[str] = []
    for summary in active_users:
        uname = str(summary.get("username") or "").strip()
        if not uname:
            continue
        full_user = call_storage.get_admin_user_by_username(uname, include_password_hash=True)
        if full_user and verify_password(DEFAULT_NONPROD_BOOTSTRAP_PASSWORD, full_user.get("password_hash") or ""):
            offenders.append(uname)
    return offenders


def assert_no_default_bootstrap_credentials_in_restricted_env() -> None:
    """
    Fail-closed guard (M-04) preventing production or staging startup when either:
    1) ADMIN_BOOTSTRAP_PASSWORD is set to the known non-prod default, or
    2) An existing DB migrated into prod/staging still has an active user using it.
    """
    if (settings.ENVIRONMENT or "").strip().lower() not in ("production", "staging"):
        return

    raw_pw = (settings.ADMIN_BOOTSTRAP_PASSWORD or "").strip()
    if settings.ADMIN_BOOTSTRAP_ENABLED and raw_pw == DEFAULT_NONPROD_BOOTSTRAP_PASSWORD:
        raise ValueError(
            f"[Security] Startup rejected: Default non-production ADMIN_BOOTSTRAP_PASSWORD "
            f"is prohibited in {settings.ENVIRONMENT}."
        )

    offenders = detect_default_bootstrap_credential_users()
    if offenders:
        raise ValueError(
            f"[Security] Startup rejected: Active admin account(s) {offenders} still use the "
            f"non-production default bootstrap password in {settings.ENVIRONMENT}. Rotate credentials before startup."
        )


def ensure_bootstrap_admin() -> Optional[Dict[str, Any]]:
    """
    Idempotently seeds the initial SUPER_ADMIN only when admin_users is empty
    and bootstrap is enabled with a valid effective password.
    Never overwrites existing users.
    """
    if not settings.ADMIN_BOOTSTRAP_ENABLED:
        return None
    bootstrap_password = settings.get_effective_bootstrap_password()
    if not bootstrap_password:
        return None
    if call_storage.count_admin_users() > 0:
        return None

    pw_hash = hash_password(bootstrap_password)
    seeded = call_storage.bootstrap_admin_user_if_absent(
        username=settings.ADMIN_BOOTSTRAP_USERNAME or "admin",
        password_hash=pw_hash,
        email=settings.ADMIN_BOOTSTRAP_EMAIL or None,
        full_name=settings.ADMIN_BOOTSTRAP_FULL_NAME or "System Super Administrator",
        role="SUPER_ADMIN",
    )
    if seeded:
        logger.info(
            "[AdminAuth] Bootstrapped initial SUPER_ADMIN user '%s'.",
            seeded["username"],
        )
    return seeded


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value: Any) -> Any:
    """Neutralizes spreadsheet formula injection (CWE-1236) in exported CSV cells."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    if not text:
        return text
    stripped = text.lstrip(" \t\r\n")
    if text.startswith(_CSV_FORMULA_PREFIXES) or (
        stripped and stripped.startswith(("=", "+", "-", "@"))
    ):
        return f"'{text}"
    return text


def sanitize_csv_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Returns a copy of a CSV row dict with all cell values formula-sanitized."""
    return {key: sanitize_csv_cell(val) for key, val in row.items()}
