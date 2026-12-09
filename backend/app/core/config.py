"""
Application configuration for CityLinc Multilingual Voice Agent.
Loads configuration from backend/.env and system environment.
"""
import hashlib
import hmac
import ipaddress
import os
import re
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple
from urllib.parse import urlsplit
from dotenv import load_dotenv

# Base paths
APP_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = APP_DIR.parent
ROOT_DIR = BACKEND_DIR.parent

# Load .env files in priority order: backend/.env, then root .env.
# In production/staging process environments (e.g. Docker Compose / systemd),
# process environment variables MUST remain authoritative and must never be
# overridden by stray local .env files.
backend_env = BACKEND_DIR / ".env"
root_env = ROOT_DIR / ".env"


def load_environment_files(
    backend_env_path: Optional[Path] = None,
    root_env_path: Optional[Path] = None,
) -> str:
    """
    Loads backend and root dotenv files while keeping production/staging process env authoritative.
    Returns the active lowercased process ENVIRONMENT check mode.
    """
    if backend_env_path is None and root_env_path is None:
        if (os.getenv("CITYLINC_SKIP_DOTENV", "") or "").strip().lower() == "true":
            return (os.getenv("ENVIRONMENT", "development") or "development").strip().lower()
    b_path = backend_env if backend_env_path is None else backend_env_path
    r_path = root_env if root_env_path is None else root_env_path
    process_env = (os.getenv("ENVIRONMENT", "") or "").strip().lower()
    is_restricted_process_env = process_env in ("production", "staging")

    if b_path and b_path.exists():
        load_dotenv(b_path, override=not is_restricted_process_env)
    if r_path and r_path.exists():
        load_dotenv(r_path, override=False)
    return (os.getenv("ENVIRONMENT", "development") or "development").strip().lower()


load_environment_files()


def resolve_call_records_db_path(raw_path: Optional[str] = None) -> Path:
    """
    Resolves the SQLite database file path from CALL_RECORDS_DB_PATH or preserves
    the default ROOT_DIR / 'data' / 'call_records.db' for local development and tests.
    Rejects empty, in-memory URIs, or existing directories.
    """
    candidate = os.getenv("CALL_RECORDS_DB_PATH", "") if raw_path is None else raw_path
    val = (candidate or "").strip()
    if not val:
        return ROOT_DIR / "data" / "call_records.db"
    if val == ":memory:" or val.lower().startswith("file::memory:"):
        raise ValueError("[Storage] CALL_RECORDS_DB_PATH cannot be an in-memory SQLite database.")
    parsed = Path(val).expanduser()
    if not parsed.is_absolute():
        parsed = ROOT_DIR / parsed
    if parsed.exists() and parsed.is_dir():
        raise ValueError(
            f"[Storage] CALL_RECORDS_DB_PATH '{parsed}' points to a directory; expected a file path."
        )
    return parsed


def validate_sqlite_parent_dir(db_path: Path) -> Path:
    """
    Ensures the target SQLite file path is not a directory and that its parent
    directory exists (or can be created) and is writable by the runtime user.
    """
    if not isinstance(db_path, Path):
        db_path = Path(db_path)

    db_str = str(db_path).strip()
    if not db_str or db_str == ":memory:" or db_str.lower().startswith("file::memory:"):
        raise ValueError("[Storage] SQLite database path cannot be empty or in-memory.")

    if db_path.exists() and db_path.is_dir():
        raise IsADirectoryError(
            f"[Storage] Configured SQLite path '{db_path}' is a directory; expected a database file path."
        )

    parent_dir = db_path.parent
    if parent_dir.exists() and not parent_dir.is_dir():
        raise NotADirectoryError(
            f"[Storage] Parent path '{parent_dir}' for SQLite DB '{db_path}' is not a directory."
        )

    try:
        parent_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(
            f"[Storage] SQLite storage directory '{parent_dir}' is unavailable or cannot be created: {exc}"
        ) from exc

    try:
        with tempfile.NamedTemporaryFile(
            mode="w+b",
            dir=parent_dir,
            prefix=".sqlite_write_probe_",
            delete=True,
        ):
            pass
    except OSError as exc:
        raise PermissionError(
            f"[Storage] SQLite storage directory '{parent_dir}' is not writable by runtime user: {exc}"
        ) from exc

    return parent_dir


def validate_sqlite_storage_path(db_path: Path, *, require_existing: bool = False) -> Path:
    """
    Validates SQLite directory creation, write permissions, and database presence safety.
    Refuses to silently create an empty replacement DB when orphaned WAL/SHM files exist
    or when an existing persistent database is expected (require_existing=True).
    """
    if not isinstance(db_path, Path):
        db_path = Path(db_path)

    validate_sqlite_parent_dir(db_path)

    wal_path = db_path.with_name(f"{db_path.name}-wal")
    shm_path = db_path.with_name(f"{db_path.name}-shm")

    if not db_path.exists():
        if wal_path.exists() or shm_path.exists():
            raise RuntimeError(
                f"[Storage] Refusing to silently create an empty SQLite database at '{db_path}': "
                "orphaned WAL/SHM files exist without the main database file."
            )
        if require_existing:
            raise FileNotFoundError(
                f"[Storage] Expected existing SQLite database at '{db_path}' is unavailable; "
                "refusing to silently create an empty replacement database."
            )
        return db_path

    try:
        with open(db_path, "r+b"):
            pass
    except OSError as exc:
        raise PermissionError(
            f"[Storage] Existing SQLite database '{db_path}' is not writable: {exc}"
        ) from exc

    if require_existing and db_path.stat().st_size == 0:
        raise RuntimeError(
            f"[Storage] Existing SQLite database '{db_path}' is 0 bytes; "
            "refusing to treat empty file as valid persistent storage."
        )

    return db_path


class Settings:
    """Runtime configuration settings."""
    PROJECT_NAME: str = "CityLinc Multilingual Voice Agent"
    VERSION: str = "1.0.0"
    
    # Network & Server
    HOST: str = os.getenv("HOST", "0.0.0.0")
    PORT: int = int(os.getenv("PORT", "8000"))
    DEBUG: bool = os.getenv("DEBUG", "false").lower() in ("true", "1", "yes")
    
    # Sarvam AI Keys & Models
    SARVAM_API_KEY: str = os.getenv("SARVAM_API_KEY", "").strip()
    SARVAM_BASE_URL: str = os.getenv("SARVAM_BASE_URL", "https://api.sarvam.ai")
    SARVAM_STT_MODEL: str = os.getenv("SARVAM_STT_MODEL", "saaras:v4")
    SARVAM_TTS_MODEL: str = os.getenv("SARVAM_TTS_MODEL", "bulbul:v3")
    SARVAM_TTS_SPEAKER: str = os.getenv("SARVAM_TTS_SPEAKER", "shubh")
    
    # Alternative LLM Provider Keys
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()
    GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "").strip()
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "").strip()
    
    # Supported Languages
    SUPPORTED_LANGUAGES: List[str] = ["mr-IN", "hi-IN", "en-IN"]
    DEFAULT_LANGUAGE: str = os.getenv("DEFAULT_LANGUAGE", "mr-IN")
    
    # Speaker mapping by language for natural tone
    SPEAKER_MAP = {
        "mr-IN": "shubh",
        "hi-IN": "shubh",
        "en-IN": "shubh"
    }
    
    # Data directory
    DATA_DIR: Path = ROOT_DIR / "data" / "raw"
    
    # Phase 4 Scalable Session & State Engine
    MAX_WEB_SESSIONS_PER_IP_PER_DAY: int = int(os.getenv("MAX_WEB_SESSIONS_PER_IP_PER_DAY", "5"))
    MAX_WEB_DURATION_SECONDS: int = int(os.getenv("MAX_WEB_DURATION_SECONDS", "300"))
    SESSION_TTL_SECONDS: int = int(os.getenv("SESSION_TTL_SECONDS", "900"))  # 15 minutes
    SESSION_LRU_MAX_SIZE: int = int(os.getenv("SESSION_LRU_MAX_SIZE", "10000"))
    SESSION_STORE_BACKEND: str = os.getenv("SESSION_STORE_BACKEND", "memory").lower()
    
    # Phase 4.5 User Call Restriction & Rate Limiting
    MAX_CONNECTED_CALLS_PER_DAY: int = int(os.getenv("MAX_CONNECTED_CALLS_PER_DAY", "3"))
    MAX_CALL_DURATION_SECONDS: int = int(os.getenv("MAX_CALL_DURATION_SECONDS", "180"))
    CALL_LIMIT_RESET_TIMEZONE: str = os.getenv("CALL_LIMIT_RESET_TIMEZONE", "Asia/Kolkata")
    TELEPHONY_AUTH_TOKEN: str = os.getenv("TELEPHONY_AUTH_TOKEN", "").strip()
    VOICELINK_AUTH_TOKEN: str = (
        os.getenv("VOICELINK_AUTH_TOKEN") or os.getenv("TELEPHONY_AUTH_TOKEN") or ""
    ).strip()
    WEBHOOK_AUTH_REQUIRED: bool = (
        os.getenv("WEBHOOK_AUTH_REQUIRED", "").strip().lower() in ("true", "1", "yes")
        if os.getenv("WEBHOOK_AUTH_REQUIRED", "").strip()
        else (os.getenv("ENVIRONMENT", "development").strip().lower() in ("production", "staging"))
    )
    WEBHOOK_QUERY_TOKEN_ENABLED: bool = (
        os.getenv("WEBHOOK_QUERY_TOKEN_ENABLED", "").strip().lower() in ("true", "1", "yes")
        if os.getenv("WEBHOOK_QUERY_TOKEN_ENABLED", "").strip()
        else (os.getenv("ENVIRONMENT", "development").strip().lower() not in ("production", "staging"))
    )
    EXOTEL_VOICEBOT_BASIC_USER: str = os.getenv("EXOTEL_VOICEBOT_BASIC_USER", "").strip()
    EXOTEL_VOICEBOT_BASIC_PASS: str = os.getenv("EXOTEL_VOICEBOT_BASIC_PASS", "").strip()
    EXOTEL_WSS_TICKET_SECRET: str = os.getenv("EXOTEL_WSS_TICKET_SECRET", "").strip()
    EXOTEL_WS_TICKET_TTL_SECONDS: int = max(
        30, min(300, int(os.getenv("EXOTEL_WS_TICKET_TTL_SECONDS", "120")))
    )
    EXOTEL_ALLOWED_IPS: List[str] = [
        x.strip() for x in os.getenv("EXOTEL_ALLOWED_IPS", "").split(",") if x.strip()
    ]
    VOICELINK_INBOUND_DID: str = os.getenv("VOICELINK_INBOUND_DID", "919484957050").strip()
    EXOTEL_ACCOUNT_SID: str = os.getenv("EXOTEL_ACCOUNT_SID", "").strip()
    EXOTEL_API_KEY: str = os.getenv("EXOTEL_API_KEY", "").strip()
    EXOTEL_API_TOKEN: str = os.getenv("EXOTEL_API_TOKEN", "").strip()
    EXOTEL_SUBDOMAIN: str = os.getenv("EXOTEL_SUBDOMAIN", "api.exotel.com").strip()
    DATABASE_URL: str = os.getenv("DATABASE_URL", "").strip()
    DEFAULT_CALL_RECORDS_DB_PATH: Path = ROOT_DIR / "data" / "call_records.db"
    CALL_RECORDS_DB_PATH: Path = resolve_call_records_db_path()
    SQLITE_REQUIRE_EXISTING_DB: bool = os.getenv("SQLITE_REQUIRE_EXISTING_DB", "false").lower() == "true"

    # Security & Administration
    POLICY_ADMIN_API_KEY: str = os.getenv("POLICY_ADMIN_API_KEY", "").strip()
    REDIS_URL: str = os.getenv("REDIS_URL", "").strip()
    POLICY_BROADCAST_READY_TIMEOUT: float = float(os.getenv("POLICY_BROADCAST_READY_TIMEOUT", "5.0"))
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development").lower()
    _default_allowed_origins: str = (
        ""
        if os.getenv("ENVIRONMENT", "development").lower() in ("production", "staging")
        else "http://localhost:3000,http://127.0.0.1:8000,http://localhost:8000,http://localhost:5173,http://127.0.0.1:5173"
    )
    ALLOWED_ORIGINS: List[str] = [
        x.strip() for x in os.getenv("ALLOWED_ORIGINS", _default_allowed_origins).split(",")
        if x.strip()
    ]
    _default_allowed_hosts: str = (
        ""
        if os.getenv("ENVIRONMENT", "development").lower() in ("production", "staging")
        else "localhost,127.0.0.1,testserver"
    )
    ALLOWED_HOSTS: List[str] = [
        x.strip() for x in os.getenv("ALLOWED_HOSTS", _default_allowed_hosts).split(",")
        if x.strip()
    ]

    # Admin Console Authentication, JWT & Bootstrap Defaults
    VALID_ENVIRONMENTS = ("development", "staging", "production", "test")
    ADMIN_JWT_MIN_LENGTH: int = 32
    ADMIN_JWT_MIN_UNIQUE_CHARS: int = 8
    ADMIN_JWT_SECRET: str = os.getenv("ADMIN_JWT_SECRET", "").strip()
    ADMIN_JWT_ALGORITHM: str = "HS256"
    ADMIN_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ADMIN_TOKEN_EXPIRE_MINUTES", "480"))
    ADMIN_BOOTSTRAP_ENABLED: bool = os.getenv("ADMIN_BOOTSTRAP_ENABLED", "true").lower() == "true"
    ADMIN_BOOTSTRAP_USERNAME: str = os.getenv("ADMIN_BOOTSTRAP_USERNAME", "admin").strip()
    ADMIN_BOOTSTRAP_PASSWORD: str = os.getenv(
        "ADMIN_BOOTSTRAP_PASSWORD",
        "" if os.getenv("ENVIRONMENT", "development").lower() in ("production", "staging") else "CityLinc@Admin2026!",
    ).strip()
    ADMIN_BOOTSTRAP_EMAIL: str = os.getenv("ADMIN_BOOTSTRAP_EMAIL", "admin@citylinc.nmscdcl.in").strip()
    ADMIN_BOOTSTRAP_FULL_NAME: str = os.getenv("ADMIN_BOOTSTRAP_FULL_NAME", "System Super Administrator").strip()

    # Phase R2.4: Login Brute-Force Protection & Trusted Reverse Proxies
    # Comma-separated IPs or CIDRs allowed to supply X-Forwarded-For / X-Real-IP headers.
    # Empty by default so untrusted direct clients cannot spoof rate-limit IPs.
    ADMIN_TRUSTED_PROXY_IPS: List[str] = [
        x.strip() for x in os.getenv("ADMIN_TRUSTED_PROXY_IPS", "").split(",") if x.strip()
    ]
    FORWARDED_ALLOW_IPS: str = (os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1") or "127.0.0.1").strip()
    # Loopback / ops bastion IPs exempt from cross-IP global account lockout DoS (still per-IP & pair limited)
    ADMIN_LOGIN_BREAKGLASS_ALLOW_IPS: List[str] = [
        x.strip() for x in os.getenv("ADMIN_LOGIN_BREAKGLASS_ALLOW_IPS", "127.0.0.1,::1").split(",") if x.strip()
    ]
    ADMIN_LOGIN_WINDOW_SECONDS: int = int(os.getenv("ADMIN_LOGIN_WINDOW_SECONDS", "900"))
    ADMIN_LOGIN_IP_MAX_ATTEMPTS: int = int(os.getenv("ADMIN_LOGIN_IP_MAX_ATTEMPTS", "20"))
    ADMIN_LOGIN_ACCOUNT_IP_MAX_ATTEMPTS: int = int(os.getenv("ADMIN_LOGIN_ACCOUNT_IP_MAX_ATTEMPTS", "5"))
    ADMIN_LOGIN_ACCOUNT_GLOBAL_MAX_ATTEMPTS: int = int(os.getenv("ADMIN_LOGIN_ACCOUNT_GLOBAL_MAX_ATTEMPTS", "25"))
    ADMIN_LOGIN_LOCKOUT_SECONDS: int = int(os.getenv("ADMIN_LOGIN_LOCKOUT_SECONDS", "900"))
    ADMIN_LOGIN_ACCOUNT_GLOBAL_LOCKOUT_SECONDS: int = int(os.getenv("ADMIN_LOGIN_ACCOUNT_GLOBAL_LOCKOUT_SECONDS", "60"))
    ADMIN_LOGIN_PROGRESSIVE_DELAY_ENABLED: bool = (
        os.getenv("ADMIN_LOGIN_PROGRESSIVE_DELAY_ENABLED", "true").lower() == "true"
    )
    ADMIN_LOGIN_MAX_DELAY_SECONDS: float = float(os.getenv("ADMIN_LOGIN_MAX_DELAY_SECONDS", "3.0"))
    ADMIN_LOGIN_RL_FAIL_CLOSED_ON_REDIS_OUTAGE: bool = (
        os.getenv("ADMIN_LOGIN_RL_FAIL_CLOSED_ON_REDIS_OUTAGE", "false").lower() == "true"
    )

    # Phase J1 Gate 5: Controlled Pilot Governance Parameters
    PILOT_MODE_ENABLED: bool = os.getenv("PILOT_MODE_ENABLED", "false").lower() == "true"
    PILOT_AUTHORIZED_TOKEN: str = os.getenv("PILOT_AUTHORIZED_TOKEN", "").strip()
    PILOT_DID: str = os.getenv("PILOT_DID", "02532990001").strip()
    PILOT_MAX_CONCURRENCY: int = int(os.getenv("PILOT_MAX_CONCURRENCY", "2"))
    PILOT_WHITELIST: str = os.getenv("PILOT_WHITELIST", "").strip()

    # Bus Pass Booking Feature Kill Switch (server-side authoritative gate, default disabled)
    PASS_BOOKING_ENABLED: bool = (
        os.getenv("PASS_BOOKING_ENABLED", "false").strip().lower() in ("true", "1", "yes")
    )

    @property
    def effective_voicelink_auth_token(self) -> str:
        """
        Resolves telephony webhook shared secret with explicit VOICELINK_AUTH_TOKEN precedence
        and TELEPHONY_AUTH_TOKEN fallback (including when VOICELINK_AUTH_TOKEN is blank).
        """
        return (self.VOICELINK_AUTH_TOKEN or self.TELEPHONY_AUTH_TOKEN or "").strip()

    @property
    def effective_exotel_wss_ticket_secret(self) -> str:
        """
        Resolves the HMAC signing secret for short-lived Exotel WSS handshake tickets.
        Uses dedicated EXOTEL_WSS_TICKET_SECRET when configured, or a domain-separated
        HMAC key derived from effective_voicelink_auth_token so permanent tokens are
        never reused verbatim as ticket signing keys.
        """
        explicit = (self.EXOTEL_WSS_TICKET_SECRET or "").strip()
        if explicit:
            return explicit
        base = self.effective_voicelink_auth_token
        if not base:
            return ""
        return hmac.new(
            base.encode("utf-8"),
            b"citylinc:exotel_wss_ticket_v1",
            hashlib.sha256,
        ).hexdigest()

    @property
    def has_policy_admin_key(self) -> bool:
        """Returns True if a valid (>=16 chars) policy admin key is configured."""
        return bool(self.POLICY_ADMIN_API_KEY and len(self.POLICY_ADMIN_API_KEY) >= 16)

    @property
    def is_insecure_admin_key(self) -> bool:
        """Returns True if POLICY_ADMIN_API_KEY is missing, too short, or a known placeholder."""
        val = self.POLICY_ADMIN_API_KEY.lower()
        if not val or len(val) < 16:
            return True
        known_insecure = ("staging_policy_admin_key", "replace_in_vault", "change_me", "admin123", "secret", "password")
        return any(x in val for x in known_insecure)

    @property
    def is_valid_environment(self) -> bool:
        """Returns True if ENVIRONMENT is an explicit recognized deployment mode."""
        return self.ENVIRONMENT in self.VALID_ENVIRONMENTS

    @property
    def admin_jwt_secret_validation_error(self) -> Optional[str]:
        """
        Validates ADMIN_JWT_SECRET against HS256 cryptographic policy without revealing the secret.
        Returns a descriptive reason string if invalid/weak, or None if valid.
        Policy: non-empty, >= 32 chars (256-bit minimum for HS256), >= 8 distinct characters,
        no placeholder substrings, and not the legacy deterministic path-derived digest.
        """
        val = (self.ADMIN_JWT_SECRET or "").strip()
        if not val:
            return "missing or empty"
        if len(val) < self.ADMIN_JWT_MIN_LENGTH:
            return f"shorter than {self.ADMIN_JWT_MIN_LENGTH} characters"
        if len(set(val)) < self.ADMIN_JWT_MIN_UNIQUE_CHARS:
            return "insufficient character diversity"
        lowered = val.lower()
        known_insecure = (
            "replace_in_vault",
            "change_me",
            "changeme",
            "admin123",
            "secret",
            "password",
            "dev-insecure",
            "your_",
            "your-",
            "dummy",
            "example",
            "placeholder",
            "default",
            "citylinc-dev-admin-jwt",
        )
        if any(x in lowered for x in known_insecure):
            return "matches insecure placeholder policy"
        legacy_path_digest = hashlib.sha256(f"citylinc-dev-admin-jwt:{ROOT_DIR}".encode("utf-8")).hexdigest()
        if val == legacy_path_digest:
            return "matches retired deterministic path digest"
        return None

    @property
    def is_insecure_admin_jwt_secret(self) -> bool:
        """Returns True if ADMIN_JWT_SECRET is missing, weak (<32 chars), or a known placeholder."""
        return self.admin_jwt_secret_validation_error is not None

    @property
    def effective_admin_jwt_secret(self) -> str:
        """
        Returns the explicit HS256 signing secret for admin JWTs.
        Always fails closed with ValueError when ENVIRONMENT is unrecognized or
        ADMIN_JWT_SECRET fails cryptographic validation (no deterministic or implicit fallback).
        """
        if not self.is_valid_environment:
            raise ValueError(
                f"[Security] Startup rejected: Unrecognized ENVIRONMENT '{self.ENVIRONMENT}'. "
                f"Expected one of: {', '.join(self.VALID_ENVIRONMENTS)}."
            )
        reason = self.admin_jwt_secret_validation_error
        if reason:
            raise ValueError(
                f"[Security] Startup rejected: Missing or insecure ADMIN_JWT_SECRET ({reason}). "
                f"Configure an explicit random secret (>= {self.ADMIN_JWT_MIN_LENGTH} characters)."
            )
        return self.ADMIN_JWT_SECRET.strip()

    def get_effective_bootstrap_password(self) -> Optional[str]:
        """
        Returns the bootstrap SUPER_ADMIN password when seeding is permitted.
        In production/staging, returns None if unset or placeholder (never seeds a hardcoded default).
        In development/non-prod, returns ADMIN_BOOTSTRAP_PASSWORD (defaulting to 'CityLinc@Admin2026!').
        """
        val = (self.ADMIN_BOOTSTRAP_PASSWORD or "").strip()
        if self.ENVIRONMENT in ("production", "staging"):
            if not val or len(val) < 12 or val == "CityLinc@Admin2026!":
                return None
            lowered = val.lower()
            placeholders = ("replace_in_vault", "change_me", "admin123", "password", "secret", "your_")
            if any(p in lowered for p in placeholders):
                return None
            return val
        return val or "CityLinc@Admin2026!"
    
    @property
    def has_sarvam_key(self) -> bool:
        """Returns True if a Sarvam API key is configured."""
        val = (self.SARVAM_API_KEY or "").strip()
        lowered = val.lower()
        return bool(val and len(val) > 8 and not lowered.startswith(("your_", "your-")))

    @property
    def has_gemini_key(self) -> bool:
        """Returns True if a Google Gemini API key is configured."""
        val = (self.GEMINI_API_KEY or "").strip()
        lowered = val.lower()
        return bool(val and len(val) > 8 and not lowered.startswith(("your_", "your-")))

    @property
    def has_any_llm_key(self) -> bool:
        """Returns True if any LLM API key is configured."""
        return bool(self.has_sarvam_key or self.OPENAI_API_KEY or self.GROQ_API_KEY)

def resolve_cors_settings(env: str, configured_origins: List[str]) -> Tuple[List[str], bool]:
    """
    Validates CORS origins and credentials policy per environment (M-03).
    Fails closed in both production and staging if origins are empty or contain '*'.
    Never enables allow_credentials=True alongside wildcard '*'.
    """
    env_norm = (env or "development").strip().lower()
    origins = [o.strip() for o in configured_origins if o and o.strip()]

    if env_norm in ("production", "staging"):
        if not origins or "*" in origins:
            raise ValueError(
                f"[Security] {env_norm.title()} startup rejected: Wildcard ('*') or empty ALLOWED_ORIGINS "
                f"is not permitted in {env_norm} environment. Configure explicit trusted domains in ALLOWED_ORIGINS."
            )
        return origins, True

    if not origins:
        return [], False
    if "*" in origins:
        return ["*"], False

    if env_norm == "development":
        for _dev_origin in ("http://localhost:5173", "http://127.0.0.1:5173"):
            if _dev_origin not in origins:
                origins.append(_dev_origin)
    return origins, True


def resolve_allowed_hosts(env: str, configured_hosts: List[str]) -> List[str]:
    """
    Validates HTTP Host allowlist per environment (M-03 TrustedHostMiddleware).
    Fails closed in both production and staging if hosts are empty or contain '*'.
    """
    env_norm = (env or "development").strip().lower()
    hosts = [h.strip() for h in configured_hosts if h and h.strip()]

    if env_norm in ("production", "staging"):
        if not hosts or "*" in hosts:
            raise ValueError(
                f"[Security] {env_norm.title()} startup rejected: Wildcard ('*') or empty ALLOWED_HOSTS "
                f"is not permitted in {env_norm} environment. Configure explicit hostnames in ALLOWED_HOSTS."
            )
        return hosts

    return hosts or ["localhost", "127.0.0.1", "testserver"]


def ip_matches_allowlist(candidate_ip: str, entries: List[str]) -> bool:
    """Returns True if candidate_ip matches any literal, IP address, or CIDR entry."""
    host = (candidate_ip or "").strip()
    if not host or not entries:
        return False
    if host in entries:
        return True
    try:
        addr = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    for entry in entries:
        try:
            if "/" in entry:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif addr == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


_REDIS_URL_SAFE_PW_RE = re.compile(r"^[A-Za-z0-9._~-]+$")
_REDIS_PW_PLACEHOLDERS = ("replace_in_vault", "change_me", "changeme", "your_", "placeholder", "example")


def validate_redis_password_safety(password: Optional[str], min_length: int = 12) -> Tuple[bool, str]:
    """
    Validates REDIS_PASSWORD without exposing its value.
    Enforces URL-safe unreserved characters so Compose unescaped interpolation
    into redis://:${REDIS_PASSWORD}@host:port/db cannot corrupt URL parsing.
    """
    val = (password or "").strip()
    if not val:
        return False, "REDIS_PASSWORD is missing or empty."
    if len(val) < min_length:
        return False, f"REDIS_PASSWORD must be at least {min_length} characters."
    lowered = val.lower()
    if any(p in lowered for p in _REDIS_PW_PLACEHOLDERS):
        return False, "REDIS_PASSWORD matches an insecure placeholder."
    if not _REDIS_URL_SAFE_PW_RE.fullmatch(val):
        return (
            False,
            "REDIS_PASSWORD contains URL-unsafe characters; use hexadecimal or [A-Za-z0-9._~-] only.",
        )
    return True, "REDIS_PASSWORD passes URL-safety validation."


def validate_redis_url_safety(redis_url: Optional[str], *, require_password: bool = False) -> Tuple[bool, str]:
    """
    Safely validates REDIS_URL structure and credential safety without leaking secrets.
    """
    raw = (redis_url or "").strip()
    if not raw:
        return False, "REDIS_URL is missing or empty."
    if any(ch.isspace() for ch in raw):
        return False, "REDIS_URL contains invalid whitespace."
    if "://" not in raw:
        return False, "REDIS_URL is missing a scheme separator."

    _, after_scheme = raw.split("://", 1)
    authority = after_scheme.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if authority.count("@") > 1:
        return False, "REDIS_URL contains malformed or unescaped '@' in authority."

    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return False, "REDIS_URL could not be safely parsed."

    if parsed.scheme not in ("redis", "rediss"):
        return False, "REDIS_URL must use 'redis://' or 'rediss://' scheme."
    if not parsed.hostname:
        return False, "REDIS_URL must include a non-empty hostname."
    if port is not None and not (1 <= port <= 65535):
        return False, "REDIS_URL specifies an out-of-range port."

    if require_password:
        ok_pw, reason_pw = validate_redis_password_safety(parsed.password)
        if not ok_pw:
            return False, f"REDIS_URL credential invalid: {reason_pw}"

    return True, "REDIS_URL is valid and safe."


_WEBHOOK_TOKEN_PLACEHOLDERS = (
    "replace_in_vault",
    "change_me",
    "changeme",
    "your_",
    "your-",
    "placeholder",
    "example",
    "admin123",
    "secret",
    "password",
    "dummy",
)


def validate_webhook_auth_token(token: Optional[str], min_length: int = 16) -> Tuple[bool, str]:
    """
    Validates telephony webhook shared secret without ever echoing the token value.
    Rejects empty, short, or placeholder strings.
    """
    val = (token or "").strip()
    if not val:
        return False, "VOICELINK_AUTH_TOKEN / TELEPHONY_AUTH_TOKEN is missing or blank."
    if len(val) < min_length:
        return False, f"webhook auth token must be at least {min_length} characters."
    lowered = val.lower()
    if any(p in lowered for p in _WEBHOOK_TOKEN_PLACEHOLDERS):
        return False, "webhook auth token matches an insecure placeholder policy."
    return True, "Webhook auth token passes safety validation."


def validate_trusted_proxy_config(
    admin_trusted_proxies: List[str],
    forwarded_allow_ips: str,
    exotel_allowed_ips: Optional[List[str]] = None,
) -> None:
    """
    Fail-closed guard ensuring restricted environments never trust wildcard ('*')
    or all-IPv4/IPv6 ('0.0.0.0/0', '::/0') forwarded proxy or Exotel IP sources.
    """
    unsafe_tokens = {"*", "0.0.0.0/0", "::/0"}
    for entry in admin_trusted_proxies or []:
        if (entry or "").strip() in unsafe_tokens:
            raise ValueError(
                "[Security] Startup rejected: Wildcard/global CIDR is not permitted in ADMIN_TRUSTED_PROXY_IPS."
            )
    for token in (forwarded_allow_ips or "").split(","):
        if token.strip() in unsafe_tokens:
            raise ValueError(
                "[Security] Startup rejected: Wildcard/global CIDR is not permitted in FORWARDED_ALLOW_IPS."
            )
    for entry in exotel_allowed_ips or []:
        clean = (entry or "").strip()
        if not clean:
            continue
        if clean in unsafe_tokens:
            raise ValueError(
                "[Security] Startup rejected: Wildcard/global CIDR is not permitted in EXOTEL_ALLOWED_IPS."
            )
        try:
            net = ipaddress.ip_network(clean, strict=False)
            if net.prefixlen == 0:
                raise ValueError("Zero-prefix CIDR is not permitted in EXOTEL_ALLOWED_IPS.")
        except ValueError as exc:
            raise ValueError(
                f"[Security] Startup rejected: Invalid IP/CIDR entry in EXOTEL_ALLOWED_IPS: {exc}"
            ) from exc


settings = Settings()

