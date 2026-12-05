"""
Admin Auth, Users & RBAC (Module 9) and Append-Only Audit Logs (Module 10) Routes.
Mounted under /api/admin.
"""
import asyncio
import csv
import io
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field, field_validator

from backend.app.core.admin_auth import (
    ADMIN_ROLES,
    ROLE_CATALOG,
    create_access_token,
    ensure_bootstrap_admin,
    extract_client_ip,
    get_current_admin_user,
    hash_password,
    record_admin_audit_log,
    require_roles,
    sanitize_csv_row,
    verify_password_constant_time,
)
from backend.app.core.config import BACKEND_DIR, settings
from backend.app.core.login_rate_limiter import LoginProtectionUnavailableError, login_rate_limiter
from backend.app.database.call_storage import call_storage
from backend.app.integrations.sarvam.stt import stt_client
from backend.app.integrations.sarvam.tts import tts_client
from backend.app.services.circuit_breaker import (
    groq_circuit_breaker,
    openai_circuit_breaker,
    sarvam_circuit_breaker,
)
from backend.app.services.citylinc_knowledge import knowledge_service
from backend.app.services.dynamic_tts_cache import dynamic_tts_cache

router = APIRouter(tags=["Admin Auth, RBAC & Audit"])


# =============================================================================
# Request / Response Schemas
# =============================================================================

class AdminLoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class AdminUserCreateRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    email: Optional[str] = Field(default=None, max_length=160)
    full_name: str = Field(..., min_length=1, max_length=120)
    password: str = Field(..., min_length=8, max_length=128)
    role: str = Field(..., min_length=2, max_length=40)
    is_active: bool = True

    @field_validator("full_name")
    @classmethod
    def _validate_full_name(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Full name must not be blank")
        return v

    @field_validator("password")
    @classmethod
    def _validate_password_non_blank(cls, v: str) -> str:
        if not v or len(v.strip()) < 8:
            raise ValueError("Password must contain at least 8 non-whitespace characters")
        return v


class AdminUserUpdateRequest(BaseModel):
    email: Optional[str] = Field(default=None, max_length=160)
    full_name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    role: Optional[str] = Field(default=None, min_length=2, max_length=40)
    is_active: Optional[bool] = None
    password: Optional[str] = Field(default=None, min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def _validate_optional_password(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and len(v.strip()) < 8:
            raise ValueError("Password must contain at least 8 non-whitespace characters")
        return v


class AdminChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _validate_new_password(cls, v: str) -> str:
        if not v or len(v.strip()) < 8:
            raise ValueError("New password must contain at least 8 non-whitespace characters")
        return v


class SarvamKeyUpdateRequest(BaseModel):
    sarvam_api_key: str = Field(..., min_length=12, max_length=256)
    persist_to_env: bool = True
    reset_circuit_breaker: bool = True

    @field_validator("sarvam_api_key")
    @classmethod
    def _validate_sarvam_api_key(cls, v: str) -> str:
        clean = (v or "").strip()
        if len(clean) < 12 or any(ch.isspace() for ch in clean):
            raise ValueError("Sarvam API key must be at least 12 non-whitespace characters without spaces.")
        lowered = clean.lower()
        blocked_prefixes = ("your_", "placeholder", "dummy", "change_me", "replace_in_vault", "test-")
        if any(lowered.startswith(prefix) for prefix in blocked_prefixes):
            raise ValueError("Placeholder Sarvam API key values are not allowed.")
        return clean


def _mask_api_key(key: str) -> Optional[str]:
    clean = (key or "").strip()
    if not clean or clean.lower().startswith("your_"):
        return None
    if len(clean) <= 6:
        return "*" * len(clean)
    return "****" + clean[-4:]


def _upsert_env_var(env_path: Path, key: str, value: str) -> None:
    if "\r" in value or "\n" in value:
        raise ValueError("Environment value must be single-line.")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    new_line = f"{key}={value}"
    replaced = False
    out_lines: List[str] = []
    for line in lines:
        if pattern.match(line):
            if not replaced:
                out_lines.append(new_line)
                replaced = True
        else:
            out_lines.append(line)
    if not replaced:
        out_lines.append(new_line)
    env_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


# =============================================================================
# Module 9: Authentication Endpoints
# =============================================================================

@router.post("/auth/login")
async def admin_login(payload: AdminLoginRequest, request: Request) -> Dict[str, Any]:
    """
    Authenticates an admin user, creates a persisted admin_sessions record,
    issues an HS256 JWT bearer token, and writes an append-only audit entry.
    """
    ensure_bootstrap_admin()

    username_clean = payload.username.strip()
    client_ip = extract_client_ip(request) or "unknown"

    try:
        rl_decision = login_rate_limiter.check_allowed(client_ip, username_clean)
    except LoginProtectionUnavailableError:
        record_admin_audit_log(
            action="LOGIN_UNAVAILABLE",
            resource_type="auth",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            request=request,
            actor=None,
            details={"username": username_clean, "reason": "rate_limit_store_unavailable"},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication protection temporarily unavailable. Please try again later.",
        )

    if not rl_decision.allowed:
        record_admin_audit_log(
            action="LOGIN_RATE_LIMITED",
            resource_type="auth",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            request=request,
            actor=None,
            details={
                "username": username_clean,
                "scope": rl_decision.scope,
                "retry_after_seconds": rl_decision.retry_after_seconds,
                "backend": rl_decision.backend,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Please wait before trying again.",
            headers={"Retry-After": str(rl_decision.retry_after_seconds)},
        )

    user = call_storage.get_admin_user_by_username(username_clean, include_password_hash=True)
    pw_valid = verify_password_constant_time(
        payload.password,
        user.get("password_hash", "") if user else None,
    )
    if not user or not pw_valid:
        try:
            outcome = login_rate_limiter.record_failure(client_ip, username_clean)
        except LoginProtectionUnavailableError:
            record_admin_audit_log(
                action="LOGIN_UNAVAILABLE",
                resource_type="auth",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                request=request,
                actor=None,
                details={"username": username_clean, "reason": "rate_limit_store_unavailable"},
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication protection temporarily unavailable. Please try again later.",
            )

        record_admin_audit_log(
            action="LOGIN_FAILED",
            resource_type="auth",
            status_code=status.HTTP_401_UNAUTHORIZED,
            request=request,
            actor=None,
            details={
                "username": username_clean,
                "reason": "invalid_credentials",
                "attempt_count": outcome.pair_fail_count,
                "locked_now": outcome.locked_now,
                "lockout_scope": outcome.scope,
            },
        )
        if outcome.locked_now:
            record_admin_audit_log(
                action="LOGIN_RATE_LIMITED",
                resource_type="auth",
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                request=request,
                actor=None,
                details={
                    "username": username_clean,
                    "scope": outcome.scope,
                    "retry_after_seconds": outcome.retry_after_seconds,
                    "backend": outcome.backend,
                },
            )
        elif outcome.progressive_delay_seconds > 0:
            await asyncio.sleep(outcome.progressive_delay_seconds)

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    if not user.get("is_active"):
        try:
            login_rate_limiter.record_failure(client_ip, username_clean)
        except LoginProtectionUnavailableError:
            pass
        record_admin_audit_log(
            action="LOGIN_DENIED_INACTIVE",
            resource_type="auth",
            status_code=status.HTTP_403_FORBIDDEN,
            request=request,
            actor=user,
            resource_id=user["user_id"],
            details={"username": username_clean, "reason": "account_inactive"},
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated",
        )

    login_rate_limiter.record_success(client_ip, username_clean)

    session_id = str(uuid.uuid4())
    token, token_jti, expires_at = create_access_token(user, session_id=session_id)
    call_storage.create_admin_session(
        user_id=user["user_id"],
        token_jti=token_jti,
        expires_at=expires_at,
        ip_address=extract_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        session_id=session_id,
    )
    call_storage.touch_admin_user_login(user["user_id"])
    refreshed_user = call_storage.get_admin_user_by_id(user["user_id"], include_password_hash=False) or {
        k: v for k, v in user.items() if k != "password_hash"
    }

    record_admin_audit_log(
        action="LOGIN_SUCCESS",
        resource_type="auth",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=refreshed_user,
        resource_id=session_id,
        details={"session_id": session_id, "role": refreshed_user["role"]},
    )

    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": settings.ADMIN_TOKEN_EXPIRE_MINUTES * 60,
        "user": refreshed_user,
    }


@router.post("/auth/logout")
async def admin_logout(
    request: Request,
    current_user: Dict[str, Any] = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """Revokes the active admin session and writes a LOGOUT audit entry."""
    session_id = current_user["session_id"]
    call_storage.revoke_admin_session(session_id=session_id)
    record_admin_audit_log(
        action="LOGOUT",
        resource_type="auth",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id=session_id,
        details={"session_id": session_id},
    )
    return {"status": "logged_out", "session_id": session_id}


@router.get("/auth/me")
async def admin_me(
    current_user: Dict[str, Any] = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """Returns the authenticated admin user profile and role permissions."""
    role = current_user["role"]
    return {
        **current_user,
        "role_info": ROLE_CATALOG.get(role, {}),
    }


@router.post("/auth/change-password")
async def admin_change_own_password(
    payload: AdminChangePasswordRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """Allows an authenticated operator to rotate their own password after verifying the current one."""
    user_with_hash = call_storage.get_admin_user_by_id(
        current_user["user_id"],
        include_password_hash=True,
    )
    if not user_with_hash or not verify_password_constant_time(
        payload.current_password,
        user_with_hash.get("password_hash", ""),
    ):
        record_admin_audit_log(
            action="ADMIN_PASSWORD_CHANGE_FAILED",
            resource_type="auth",
            status_code=status.HTTP_400_BAD_REQUEST,
            request=request,
            actor=current_user,
            resource_id=current_user["user_id"],
            details={"reason": "current_password_mismatch"},
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect.",
        )

    if payload.new_password == payload.current_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be different from your current password.",
        )

    call_storage.update_admin_user(
        current_user["user_id"],
        password_hash=hash_password(payload.new_password),
    )
    record_admin_audit_log(
        action="ADMIN_PASSWORD_CHANGED",
        resource_type="auth",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id=current_user["user_id"],
        details={"self_service": True},
    )
    return {"status": "password_updated", "username": current_user["username"]}


# =============================================================================
# Module 9: Admin Users & RBAC Management Endpoints
# =============================================================================

@router.get("/users/roles")
async def list_rbac_roles(
    current_user: Dict[str, Any] = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """Returns all 6 RBAC roles and their module permissions matrix."""
    return {
        "roles": [ROLE_CATALOG[r] for r in ADMIN_ROLES],
        "matrix": ROLE_CATALOG,
        "current_role": current_user["role"],
    }


@router.get("/users")
async def list_admin_users(
    role: Optional[str] = Query(default=None),
    is_active: Optional[bool] = Query(default=None),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "AUDITOR_READ_ONLY")
    ),
) -> Dict[str, Any]:
    """Lists admin users (never exposing password_hash)."""
    if role is not None and role not in ADMIN_ROLES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid role filter: {role}")
    return call_storage.list_admin_users(
        role=role,
        is_active=is_active,
        search=q,
        limit=limit,
        offset=offset,
    )


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_admin_user(
    payload: AdminUserCreateRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles("SUPER_ADMIN")),
) -> Dict[str, Any]:
    """Creates a new RBAC admin user (SUPER_ADMIN only)."""
    if payload.role not in ADMIN_ROLES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid role '{payload.role}'. Must be one of: {', '.join(ADMIN_ROLES)}",
        )

    username_clean = payload.username.strip()
    if call_storage.get_admin_user_by_username(username_clean):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Username '{username_clean}' already exists",
        )
    if payload.email and payload.email.strip() and call_storage.get_admin_user_by_email(payload.email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email address is already registered to another admin user",
        )

    pw_hash = hash_password(payload.password)
    try:
        created = call_storage.create_admin_user(
            username=username_clean,
            full_name=payload.full_name.strip(),
            password_hash=pw_hash,
            role=payload.role,
            email=payload.email,
            is_active=payload.is_active,
        )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Admin user conflict: username or email is already in use.",
        )

    record_admin_audit_log(
        action="USER_CREATED",
        resource_type="admin_user",
        status_code=status.HTTP_201_CREATED,
        request=request,
        actor=current_user,
        resource_id=created["user_id"],
        details={
            "target_username": created["username"],
            "assigned_role": created["role"],
            "is_active": created["is_active"],
        },
    )
    return created


@router.patch("/users/{user_id}")
async def update_admin_user(
    user_id: str,
    payload: AdminUserUpdateRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles("SUPER_ADMIN")),
) -> Dict[str, Any]:
    """Updates an admin user's profile, role, active state, or password (SUPER_ADMIN only)."""
    existing = call_storage.get_admin_user_by_id(user_id, include_password_hash=False)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Admin user not found")

    if payload.full_name is not None and not payload.full_name.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Full name cannot be blank",
        )
    if payload.password is not None and not payload.password.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password cannot be blank",
        )

    if payload.role is not None and payload.role not in ADMIN_ROLES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid role '{payload.role}'. Must be one of: {', '.join(ADMIN_ROLES)}",
        )

    if user_id == current_user["user_id"] and payload.is_active is False:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot deactivate your own active SUPER_ADMIN account",
        )
    if user_id == current_user["user_id"] and payload.role is not None and payload.role != "SUPER_ADMIN":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot demote your own active SUPER_ADMIN role",
        )

    is_demoting_or_deactivating_super_admin = (
        existing["role"] == "SUPER_ADMIN"
        and existing["is_active"]
        and (
            payload.is_active is False
            or (payload.role is not None and payload.role != "SUPER_ADMIN")
        )
    )
    if is_demoting_or_deactivating_super_admin:
        active_super_admins = call_storage.count_admin_users(role="SUPER_ADMIN", is_active=True)
        if active_super_admins <= 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot deactivate or demote the last active SUPER_ADMIN",
            )

    if payload.email is not None and payload.email.strip():
        other = call_storage.get_admin_user_by_email(payload.email)
        if other and other["user_id"] != user_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Email address is already registered to another admin user",
            )

    pw_hash = hash_password(payload.password) if payload.password else None
    try:
        updated = call_storage.update_admin_user(
            user_id=user_id,
            full_name=payload.full_name,
            email=payload.email,
            role=payload.role,
            is_active=payload.is_active,
            password_hash=pw_hash,
        )
    except ValueError as exc:
        if "last active SUPER_ADMIN" in str(exc):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot deactivate or demote the last active SUPER_ADMIN",
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Admin user conflict: username or email is already in use.",
        )

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Admin user not found")

    sessions_revoked = 0
    should_revoke_sessions = (
        payload.is_active is False
        or (payload.role is not None and payload.role != existing["role"])
        or pw_hash is not None
    )
    if should_revoke_sessions:
        sessions_revoked = call_storage.revoke_user_admin_sessions(user_id)

    changed_fields: List[str] = []
    if payload.full_name is not None:
        changed_fields.append("full_name")
    if payload.email is not None:
        changed_fields.append("email")
    if payload.role is not None and payload.role != existing["role"]:
        changed_fields.append("role")
    if payload.is_active is not None and payload.is_active != existing["is_active"]:
        changed_fields.append("is_active")
    if pw_hash is not None:
        changed_fields.append("password")

    record_admin_audit_log(
        action="USER_UPDATED",
        resource_type="admin_user",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id=user_id,
        details={
            "target_username": updated["username"],
            "changed_fields": changed_fields,
            "new_role": updated["role"],
            "is_active": updated["is_active"],
            "sessions_revoked": sessions_revoked,
        },
    )
    return updated


# =============================================================================
# Module 10: Append-Only Admin Audit Logs (Read & Export Only)
# =============================================================================

@router.get("/audit-logs/export")
async def export_admin_audit_logs(
    format: str = Query(default="json", pattern="^(json|csv)$"),
    actor: Optional[str] = Query(default=None),
    action: Optional[str] = Query(default=None),
    resource_type: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    limit: int = Query(default=5000, ge=1, le=10000),
    request: Request = None,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "AUDITOR_READ_ONLY")
    ),
) -> Response:
    """Exports append-only audit logs in JSON or CSV format and records export self-audit (L-03)."""
    rows = call_storage.export_audit_logs(
        actor=actor,
        action=action,
        resource_type=resource_type,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
    )

    record_admin_audit_log(
        action="AUDIT_LOGS_EXPORTED",
        resource_type="audit_log",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        details={
            "format": format,
            "count": len(rows),
            "actor_filter": actor,
            "action_filter": action,
            "resource_type_filter": resource_type,
            "date_from": date_from,
            "date_to": date_to,
        },
    )

    if format == "csv":
        buf = io.StringIO()
        fieldnames = [
            "audit_id",
            "created_at",
            "actor_user_id",
            "actor_username",
            "actor_role",
            "action",
            "resource_type",
            "resource_id",
            "method",
            "path",
            "status_code",
            "ip_address",
            "correlation_id",
            "details_json",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(sanitize_csv_row(row))
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="admin_audit_logs.csv"'},
        )

    payload_json = json.dumps(
        {"items": rows, "total": len(rows), "format": "json"},
        ensure_ascii=False,
        indent=2,
    )
    return Response(
        content=payload_json,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="admin_audit_logs.json"'},
    )


@router.get("/audit-logs")
async def query_admin_audit_logs(
    actor: Optional[str] = Query(default=None),
    action: Optional[str] = Query(default=None),
    resource_type: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "AUDITOR_READ_ONLY")
    ),
) -> Dict[str, Any]:
    """Queries append-only administrative audit logs with filtering and pagination."""
    return call_storage.query_audit_logs(
        actor=actor,
        action=action,
        resource_type=resource_type,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )


# =============================================================================
# System Settings: Runtime Architecture, Agent Usage & Credential Rotation
# =============================================================================

@router.get("/settings/runtime")
async def get_system_settings_runtime(
    current_user: Dict[str, Any] = Depends(get_current_admin_user),
) -> Dict[str, Any]:
    """
    Returns safe masked speech/LLM credential status, agent architecture/pipeline parameters,
    and live persisted agent call usage without ever returning raw secrets.
    """
    sarvam_cb = sarvam_circuit_breaker.get_quota_status()
    has_key = settings.has_sarvam_key
    is_exhausted = bool(sarvam_cb.get("is_quota_exhausted"))
    if is_exhausted:
        sarvam_status = "exhausted"
    elif not has_key:
        sarvam_status = "no_key"
    elif sarvam_cb.get("state") == "OPEN":
        sarvam_status = "error"
    else:
        sarvam_status = "active"

    ov = call_storage.get_admin_overview(days=30)
    tts_cache = dynamic_tts_cache.get_stats()

    return {
        "can_manage_credentials": current_user.get("role") == "SUPER_ADMIN",
        "sarvam": {
            "configured": bool(has_key),
            "masked_key": _mask_api_key(settings.SARVAM_API_KEY),
            "status": sarvam_status,
            "circuit_state": sarvam_cb.get("state", "CLOSED"),
            "quota_exhausted": is_exhausted,
            "base_url": settings.SARVAM_BASE_URL,
            "stt_model": settings.SARVAM_STT_MODEL,
            "tts_model": settings.SARVAM_TTS_MODEL,
            "tts_speaker": settings.SARVAM_TTS_SPEAKER,
            "fallback_stt": "google_free_stt",
            "fallback_tts": "edge_tts:AarohiNeural",
        },
        "llm_providers": {
            "gemini": {
                "configured": bool(settings.has_gemini_key),
                "model": settings.GEMINI_MODEL,
            },
            "groq": {
                "configured": bool(settings.GROQ_API_KEY),
                "circuit_state": groq_circuit_breaker.state.value,
            },
            "openai": {
                "configured": bool(settings.OPENAI_API_KEY),
                "circuit_state": openai_circuit_breaker.state.value,
            },
        },
        "agent_pipeline": {
            "supported_languages": list(settings.SUPPORTED_LANGUAGES),
            "default_language": settings.DEFAULT_LANGUAGE,
            "helpline_number": "0253-2570000",
            "inbound_did": settings.VOICELINK_INBOUND_DID,
            "pilot_mode_enabled": bool(settings.PILOT_MODE_ENABLED),
            "voice_panel_blocked": True,
            "quotas": {
                "max_connected_calls_per_day": settings.MAX_CONNECTED_CALLS_PER_DAY,
                "max_call_duration_seconds": settings.MAX_CALL_DURATION_SECONDS,
                "call_limit_reset_timezone": settings.CALL_LIMIT_RESET_TIMEZONE,
                "max_web_sessions_per_ip_per_day": settings.MAX_WEB_SESSIONS_PER_IP_PER_DAY,
                "max_web_duration_seconds": settings.MAX_WEB_DURATION_SECONDS,
            },
            "knowledge_base": {
                "routes_count": len(knowledge_service.known_rnos),
                "route_records": len(knowledge_service.routes_by_id),
                "timetables_count": len(knowledge_service.timetables),
                "stations_count": len(knowledge_service.unique_station_ids),
            },
        },
        "agent_usage": {
            "total_calls": ov.get("total_calls", 0),
            "total_calls_today": ov.get("total_calls_today", 0),
            "active_calls": ov.get("active_calls", 0),
            "completed_calls": ov.get("completed_calls", 0),
            "avg_duration_seconds": ov.get("avg_duration_seconds", 0.0),
            "language_distribution": ov.get("language_distribution", {}),
            "intent_distribution": ov.get("intent_distribution", {}),
            "tts_cache_stats": tts_cache,
        },
    }


@router.put("/settings/sarvam-key")
async def update_sarvam_api_key(
    payload: SarvamKeyUpdateRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles("SUPER_ADMIN")),
) -> Dict[str, Any]:
    """
    Rotates/configures SARVAM_API_KEY live for STT & TTS clients (SUPER_ADMIN only),
    optionally persisting to backend/.env and resetting the Sarvam circuit breaker.
    Never logs or returns the raw API key.
    """
    clean_key = payload.sarvam_api_key
    masked = _mask_api_key(clean_key)

    persisted = False
    if payload.persist_to_env:
        env_file = Path(BACKEND_DIR) / ".env"
        _upsert_env_var(env_file, "SARVAM_API_KEY", clean_key)
        persisted = True

    os.environ["SARVAM_API_KEY"] = clean_key
    settings.SARVAM_API_KEY = clean_key
    stt_client.api_key = clean_key
    tts_client.api_key = clean_key

    if payload.reset_circuit_breaker:
        sarvam_circuit_breaker.reset()

    record_admin_audit_log(
        action="SARVAM_API_KEY_UPDATED",
        resource_type="system_settings",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id="sarvam_api_key",
        details={
            "masked_key": masked,
            "persisted_to_env": persisted,
            "circuit_reset": payload.reset_circuit_breaker,
        },
    )

    return {
        "status": "updated",
        "sarvam_configured": bool(settings.has_sarvam_key),
        "masked_key": masked,
        "circuit_state": sarvam_circuit_breaker.state.value,
        "quota_exhausted": sarvam_circuit_breaker.is_quota_exhausted,
        "persisted_to_env": persisted,
    }
