"""
Admin Operations Routes (Modules 1, 2, 4, 5, 6, 8):
- Module 1: Operations Overview (/api/admin/overview)
- Module 2: Call Management & PII Masking (/api/admin/calls*)
- Module 4: Query Intelligence Review Queue (/api/admin/query-intelligence*)
- Module 5: Analytics & Trends (/api/admin/analytics*)
- Module 6: System Health & Dependency Diagnostics (/api/admin/health)
- Module 8: Read-Only Transit Knowledge Viewer (/api/admin/knowledge/*)
"""
from __future__ import annotations

import csv
import io
import json
import os
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from backend.app.core.admin_auth import (
    ADMIN_ROLES,
    mask_caller_identifier,
    mask_pii_text,
    record_admin_audit_log,
    require_roles,
    sanitize_csv_row,
)
from backend.app.core.config import settings
from backend.app.database.call_storage import call_storage
from backend.app.services.circuit_breaker import (
    groq_circuit_breaker,
    openai_circuit_breaker,
    sarvam_circuit_breaker,
)
from backend.app.services.citylinc_knowledge import knowledge_service
from backend.app.services.conversation_context import context_engine
from backend.app.services.fare_service import CityLincFareService
from backend.app.services.hybrid_policy_engine import hybrid_policy_engine
from backend.app.services.policy_broadcast import policy_broadcast_service
from backend.app.services.telephony_monitor import telephony_monitor

router = APIRouter(tags=["Admin Operations, Analytics, Health & Knowledge"])

_fare_service = CityLincFareService()


# =============================================================================
# Helpers: PII Masking & Safe Serialization
# =============================================================================

def _sanitize_call_record(call: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(call)
    # Never expose raw or reversible caller_hash to admin UI/API responses
    out.pop("caller_hash", None)
    out.pop("caller_phone", None)
    out.pop("from_number", None)
    out["caller_masked"] = mask_caller_identifier(out.get("caller_masked"))
    if out.get("termination_reason") is not None:
        out["termination_reason"] = mask_pii_text(str(out["termination_reason"]))
    if out.get("summary") is not None:
        out["summary"] = mask_pii_text(str(out["summary"]))
    return out


def _sanitize_transcript_turn(turn: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(turn)
    for field in ("user_text", "bot_response", "speech_text"):
        if out.get(field) is not None:
            out[field] = mask_pii_text(str(out[field]))
    return out


def _unfreeze(val: Any) -> Any:
    if isinstance(val, Mapping):
        return {k: _unfreeze(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_unfreeze(x) for x in val]
    if isinstance(val, (set, frozenset)):
        return sorted(_unfreeze(x) for x in val)
    return val


def _collect_health_snapshot() -> Dict[str, Any]:
    """
    Safely probes DB, Redis, Telephony (with PILOT_MODE_ENABLED=False & PBX 0253-2570000),
    STT/TTS/LLM circuit breakers, and worker metadata without leaking secrets or crashing.
    """
    # 1. Database (SQLite WAL)
    db_status = "healthy"
    db_journal = "unknown"
    db_latency_ms = None
    db_size_kb = 0.0
    db_error = None
    t0 = time.perf_counter()
    try:
        conn = call_storage._get_connection()
        try:
            jm_row = conn.execute("PRAGMA journal_mode;").fetchone()
            db_journal = str(jm_row[0]).lower() if jm_row else "unknown"
            conn.execute("SELECT 1;").fetchone()
            db_latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        finally:
            conn.close()
        if call_storage.db_path.exists():
            db_size_kb = round(call_storage.db_path.stat().st_size / 1024.0, 1)
    except Exception as exc:
        db_status = "unavailable"
        db_error = mask_pii_text(str(exc))

    # 2. Redis & Context Engine
    redis_status = "standalone"
    redis_mode = "standalone"
    redis_connected = False
    is_degraded = False
    consecutive_failures = 0
    active_ctx_count = 0
    redis_error = None
    try:
        ch = context_engine.get_health_status() or {}
        redis_connected = bool(ch.get("redis_connected", False))
        is_degraded = bool(ch.get("is_degraded", False))
        redis_mode = str(ch.get("mode") or ("redis" if redis_connected else "standalone"))
        consecutive_failures = int(ch.get("consecutive_failures") or 0)
        active_ctx_count = int(ch.get("active_sessions_count") or ch.get("local_cache_size") or 0)
        if redis_connected and not is_degraded:
            redis_status = "healthy"
        elif is_degraded:
            redis_status = "degraded"
        else:
            redis_status = "standalone"
    except Exception as exc:
        redis_status = "unavailable"
        is_degraded = True
        redis_error = mask_pii_text(str(exc))

    try:
        pb_health = policy_broadcast_service.get_health_status() or {}
    except Exception as exc:
        pb_health = {"mode": "standalone", "status": "unavailable", "error": mask_pii_text(str(exc))}

    # Fallback active session count inspection if get_health_status omitted it
    try:
        local_mgr = getattr(context_engine, "conn_manager", None)
        if local_mgr and hasattr(local_mgr, "_local_cache"):
            active_ctx_count = max(active_ctx_count, len(local_mgr._local_cache))
        elif hasattr(context_engine, "contexts"):
            active_ctx_count = max(active_ctx_count, len(context_engine.contexts))
    except Exception:
        pass

    # 3. Circuit Breakers (STT, TTS, LLM)
    sarvam_cb = sarvam_circuit_breaker.get_quota_status()
    groq_cb = groq_circuit_breaker.get_quota_status()
    openai_cb = openai_circuit_breaker.get_quota_status()

    sarvam_state = str(sarvam_cb.get("state", "CLOSED"))
    stt_status = "healthy" if (settings.has_sarvam_key and sarvam_state == "CLOSED") else "degraded"
    tts_status = "healthy" if (settings.has_sarvam_key and sarvam_state == "CLOSED") else "degraded"
    llm_groq_state = str(groq_cb.get("state", "CLOSED"))
    llm_openai_state = str(openai_cb.get("state", "CLOSED"))
    llm_status = "healthy" if (llm_groq_state == "CLOSED" or llm_openai_state == "CLOSED") else "degraded"

    # 4. Telephony & Governance (Never reveal tokens/secrets)
    exotel_configured = bool(settings.EXOTEL_ACCOUNT_SID and settings.EXOTEL_API_TOKEN)
    telephony_status = "healthy" if exotel_configured else "degraded"

    overall_status = (
        "healthy"
        if db_status == "healthy"
        and redis_status in ("healthy", "standalone")
        and stt_status == "healthy"
        and llm_status == "healthy"
        else "degraded"
    )

    database_section = {
        "status": db_status,
        "engine": "sqlite",
        "journal_mode": db_journal,
        "db_file": call_storage.db_path.name,
        "size_kb": db_size_kb,
        "latency_ms": db_latency_ms,
        "postgres_replication_active": bool(call_storage._pg_engine is not None),
        "error": db_error,
    }
    redis_section = {
        "status": redis_status,
        "mode": redis_mode,
        "redis_connected": redis_connected,
        "is_degraded": is_degraded,
        "consecutive_failures": consecutive_failures,
        "active_sessions_count": active_ctx_count,
        "error": redis_error,
    }
    telephony_section = {
        "status": telephony_status,
        "provider": "exotel",
        "configured": exotel_configured,
        "pilot_mode_enabled": bool(settings.PILOT_MODE_ENABLED),
        "pilot_did": settings.PILOT_DID,
        "main_helpline_pbx": "0253-2570000",
        "pbx_preserved": True,
        "max_calls_per_day": settings.MAX_CONNECTED_CALLS_PER_DAY,
        "max_call_duration_seconds": settings.MAX_CALL_DURATION_SECONDS,
        "ws_monitor_viewers": len(telephony_monitor._clients),
    }
    stt_section = {
        "status": stt_status,
        "primary_provider": "sarvam_ai",
        "fallback_provider": "google_free_stt",
        "model": settings.SARVAM_STT_MODEL,
        "configured": bool(settings.has_sarvam_key),
        "circuit_breaker": sarvam_cb,
    }
    tts_section = {
        "status": tts_status,
        "primary_provider": "sarvam_ai",
        "fallback_provider": "edge_tts",
        "model": settings.SARVAM_TTS_MODEL,
        "configured": bool(settings.has_sarvam_key),
        "circuit_breaker": sarvam_cb,
    }
    llm_section = {
        "status": llm_status,
        "providers": {
            "groq": {"configured": bool(settings.GROQ_API_KEY), "circuit_breaker": groq_cb},
            "openai_or_gemini": {"configured": bool(settings.OPENAI_API_KEY or settings.GEMINI_API_KEY), "circuit_breaker": openai_cb},
        },
        "circuit_breaker": groq_cb,
    }
    workers_section = {
        "status": "healthy" if pb_health.get("status") != "unavailable" else "degraded",
        "pid": os.getpid(),
        "worker_id": getattr(policy_broadcast_service, "worker_id", f"worker_{os.getpid()}"),
        "policy_broadcast": pb_health,
        "knowledge_routes_loaded": len(knowledge_service.routes_by_id),
        "knowledge_stops_loaded": len(knowledge_service.unique_station_ids),
        "knowledge_timetables_loaded": len(knowledge_service.timetables),
        "policies_loaded": len(hybrid_policy_engine.policies),
    }

    return {
        "status": overall_status,
        "environment": settings.ENVIRONMENT,
        "database": database_section,
        "redis": redis_section,
        "telephony": telephony_section,
        "stt": stt_section,
        "tts": tts_section,
        "llm": llm_section,
        "workers": workers_section,
        "subsystems": {
            "database": database_section,
            "redis": redis_section,
            "telephony": telephony_section,
            "stt": stt_section,
            "tts": tts_section,
            "llm": llm_section,
            "workers": workers_section,
        },
    }


# =============================================================================
# Request Schemas
# =============================================================================

class QIReviewRequest(BaseModel):
    action: str = Field(..., min_length=1, max_length=24)
    corrected_intent: Optional[str] = Field(default=None, max_length=100)
    notes: Optional[str] = Field(default=None, max_length=1000)


# =============================================================================
# Module 1: Operations Overview
# =============================================================================

@router.get("/overview")
async def get_operations_overview(
    days: int = Query(default=7, ge=1, le=90),
    current_user: Dict[str, Any] = Depends(require_roles(*ADMIN_ROLES)),
) -> Dict[str, Any]:
    """Returns real-time operational KPIs, charts, recent calls, priority complaints, and health summary."""
    ov = call_storage.get_admin_overview(days=days)
    health_snap = _collect_health_snapshot()

    live_ctx_sessions = int(health_snap["redis"].get("active_sessions_count") or 0)
    active_sessions = max(int(ov.get("db_active_sessions") or 0), live_ctx_sessions)

    recent_calls = [_sanitize_call_record(c) for c in ov.get("recent_calls", [])]
    priority_complaints = []
    for cmp_item in ov.get("priority_complaints", []):
        c = dict(cmp_item)
        if c.get("title"):
            c["title"] = mask_pii_text(str(c["title"]))
        priority_complaints.append(c)

    return {
        **ov,
        "active_sessions_count": active_sessions,
        "active_sessions": active_sessions,
        "recent_calls": recent_calls,
        "priority_complaints": priority_complaints,
        "health_summary": {
            "overall_status": health_snap["status"],
            "database": health_snap["database"]["status"],
            "redis": health_snap["redis"]["status"],
            "telephony": health_snap["telephony"]["status"],
            "stt": health_snap["stt"]["status"],
            "tts": health_snap["tts"]["status"],
            "llm": health_snap["llm"]["status"],
            "pilot_mode_enabled": bool(settings.PILOT_MODE_ENABLED),
        },
    }


# =============================================================================
# Module 2: Call Management (PII Masked)
# =============================================================================

@router.get("/calls")
async def list_admin_calls(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    language: Optional[str] = Query(default=None),
    intent: Optional[str] = Query(default=None),
    outcome: Optional[str] = Query(default=None),
    ist_date: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    sort_by: str = Query(default="created_at"),
    sort_order: str = Query(default="desc"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "COMPLAINT_OFFICER", "CALL_REVIEWER", "AUDITOR_READ_ONLY")
    ),
) -> Dict[str, Any]:
    """Lists persisted calls with filters, search, sorting, pagination, and strict PII masking."""
    try:
        res = call_storage.list_admin_calls(
            status=status_filter,
            language=language,
            intent=intent,
            outcome=outcome,
            ist_date=ist_date,
            date_from=date_from,
            date_to=date_to,
            q=q,
            sort_by=sort_by,
            sort_order=sort_order,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    res["items"] = [_sanitize_call_record(c) for c in res.get("items", [])]
    return res


@router.get("/calls/{call_id}")
async def get_admin_call_detail(
    call_id: str,
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "COMPLAINT_OFFICER", "CALL_REVIEWER", "AUDITOR_READ_ONLY")
    ),
) -> Dict[str, Any]:
    """Returns detailed call metadata, transcripts, evaluation, and linked complaints with strict PII masking."""
    detail = call_storage.get_admin_call_detail(call_id)
    if not detail:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Call '{call_id}' not found")

    sanitized_call = _sanitize_call_record(detail)
    transcripts = [_sanitize_transcript_turn(t) for t in detail.get("transcripts", [])]

    eval_obj = detail.get("evaluation")
    if isinstance(eval_obj, dict):
        eval_obj = dict(eval_obj)
        if eval_obj.get("summary"):
            eval_obj["summary"] = mask_pii_text(str(eval_obj["summary"]))

    linked_complaints = []
    for cmp_item in detail.get("complaints", []):
        c = dict(cmp_item)
        c["caller_masked"] = mask_caller_identifier(c.get("caller_masked"))
        if c.get("title"):
            c["title"] = mask_pii_text(str(c["title"]))
        linked_complaints.append(c)

    sanitized_call["transcripts"] = transcripts
    sanitized_call["evaluation"] = eval_obj
    sanitized_call["complaints"] = linked_complaints

    record_admin_audit_log(
        action="CALL_TRANSCRIPT_VIEWED",
        resource_type="call",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id=call_id,
        details={"turn_count": len(transcripts), "linked_complaints": len(linked_complaints)},
    )

    return {
        "call": sanitized_call,
        "transcripts": transcripts,
        "evaluation": eval_obj,
        "complaints": linked_complaints,
    }


# =============================================================================
# Module 4: Query Intelligence Review Queue
# =============================================================================

@router.get("/query-intelligence")
async def list_query_intelligence(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    category: Optional[str] = Query(default=None),
    language: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "CALL_REVIEWER", "AUDITOR_READ_ONLY")
    ),
) -> Dict[str, Any]:
    """Lists ambiguous, unresolved, out-of-domain turns and pending semantic corrections."""
    res = call_storage.list_query_intelligence_items(
        status=status_filter,
        category=category,
        language=language,
        q=q,
        limit=limit,
        offset=offset,
    )
    sanitized = []
    for it in res.get("items", []):
        row = dict(it)
        for txt_field in ("utterance", "user_utterance", "review_notes"):
            if row.get(txt_field):
                row[txt_field] = mask_pii_text(str(row[txt_field]))
        sanitized.append(row)
    res["items"] = sanitized
    return res


@router.post("/query-intelligence/sync")
async def sync_query_intelligence(
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "CALL_REVIEWER")
    ),
) -> Dict[str, Any]:
    """Scans OOD/ambiguous call transcripts and evaluation breakdowns into the review queue."""
    res = call_storage.sync_query_intelligence_items()
    record_admin_audit_log(
        action="QI_SYNC",
        resource_type="query_intelligence",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        details=res,
    )
    return res


@router.post("/query-intelligence/{item_id}/review")
async def review_query_intelligence_item(
    item_id: str,
    payload: QIReviewRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "CALL_REVIEWER")
    ),
) -> Dict[str, Any]:
    """Human-in-the-loop APPROVE/PROMOTE/REJECT/DISMISS gate for Query Intelligence items."""
    try:
        updated = call_storage.review_query_intelligence_item(
            item_id=item_id,
            action=payload.action,
            corrected_intent=payload.corrected_intent,
            notes=payload.notes,
            reviewer_user_id=current_user["user_id"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Query Intelligence item '{item_id}' not found")

    reloaded_count = 0
    if hasattr(context_engine, "reload_semantic_corrections"):
        reloaded_count = context_engine.reload_semantic_corrections()

    record_admin_audit_log(
        action=f"QI_{payload.action.strip().upper()}",
        resource_type="query_intelligence",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id=item_id,
        details={
            "action": payload.action.strip().upper(),
            "status": updated.get("status"),
            "corrected_intent": updated.get("corrected_intent") or updated.get("suggested_intent"),
            "reloaded_corrections_count": reloaded_count,
        },
    )
    return {"item": updated, "reloaded_corrections_count": reloaded_count}


@router.post("/query-intelligence/reload")
async def reload_query_intelligence_cache(
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "CALL_REVIEWER")
    ),
) -> Dict[str, Any]:
    """Reloads approved semantic corrections into context_engine memory."""
    reloaded = context_engine.reload_semantic_corrections() if hasattr(context_engine, "reload_semantic_corrections") else 0
    record_admin_audit_log(
        action="QI_CACHE_RELOADED",
        resource_type="query_intelligence",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        details={"reloaded_corrections_count": reloaded},
    )
    return {"status": "reloaded", "approved_corrections_count": reloaded}


# =============================================================================
# Module 5: Analytics & Reporting
# =============================================================================

@router.get("/analytics")
async def get_admin_analytics(
    days: int = Query(default=30, ge=1, le=36500),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(require_roles(*ADMIN_ROLES)),
) -> Dict[str, Any]:
    """Returns real SQLite analytics aggregations for trends, languages, intents, durations & SLA."""
    try:
        return call_storage.get_admin_analytics(days=days, date_from=date_from, date_to=date_to)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/analytics/export")
async def export_admin_analytics(
    format: str = Query(default="json", pattern="^(json|csv)$"),
    days: int = Query(default=30, ge=1, le=36500),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    request: Request = None,
    current_user: Dict[str, Any] = Depends(require_roles(*ADMIN_ROLES)),
) -> Response:
    """Exports analytics trends summary in JSON or CSV format."""
    try:
        data = call_storage.get_admin_analytics(days=days, date_from=date_from, date_to=date_to)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    record_admin_audit_log(
        action="ANALYTICS_EXPORTED",
        resource_type="analytics",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        details={"format": format, "days": days, "date_from": date_from, "date_to": date_to},
    )

    if format == "csv":
        buf = io.StringIO()
        fieldnames = ["date", "total_calls", "completed_calls", "failed_or_rejected_calls", "avg_duration_seconds"]
        writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in data.get("daily_trends", []):
            writer.writerow(sanitize_csv_row(row))
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="citylinc_analytics_trends.csv"'},
        )

    return Response(
        content=json.dumps(data, ensure_ascii=False, indent=2),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="citylinc_analytics.json"'},
    )


# =============================================================================
# Module 6: System Health Diagnostics
# =============================================================================

@router.get("/health")
async def get_admin_system_health(
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "SYSTEM_OPERATOR", "AUDITOR_READ_ONLY")
    ),
) -> Dict[str, Any]:
    """Returns real subsystem health checks (DB WAL, Redis, Telephony+PBX, STT/TTS/LLM breakers, Workers) without leaking secrets."""
    return _collect_health_snapshot()


# =============================================================================
# Module 8: Transit Knowledge Viewer (Strictly Read-Only)
# =============================================================================

@router.get("/knowledge/summary")
async def get_knowledge_summary(
    current_user: Dict[str, Any] = Depends(require_roles(*ADMIN_ROLES)),
) -> Dict[str, Any]:
    """Returns read-only GTFS dataset, bus passes, and policy summary metrics."""
    routes_count = len(knowledge_service.routes_by_id)
    stops_count = len(knowledge_service.unique_station_ids)
    timetables_count = len(knowledge_service.timetables)
    policies_count = len(hybrid_policy_engine.policies)
    zero_trip_ids = sorted(knowledge_service.zero_trip_route_ids)

    return {
        "read_only": True,
        "routes_count": routes_count,
        "unique_route_numbers": len(knowledge_service.known_rnos),
        "stops_count": stops_count,
        "timetables_count": timetables_count,
        "policies_count": policies_count,
        "zero_trip_route_ids": zero_trip_ids,
        "zero_trip_routes_count": len(zero_trip_ids),
        "tariff_version": _fare_service.TARIFF_VERSION,
        "tariff_status": _fare_service.TARIFF_STATUS,
        "daily_pass_inr": _fare_service.DAILY_PASS_INR,
        "pass_categories_count": len(knowledge_service.bus_passes),
        "data_sources": ["data/raw/routes/all_routes_stops.json", "data/raw/fare/bus_passes.json", "data/citylinc_policies.json"],
    }


@router.get("/knowledge/routes")
async def list_knowledge_routes(
    q: Optional[str] = Query(default=None),
    zero_trip_only: Optional[bool] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(require_roles(*ADMIN_ROLES)),
) -> Dict[str, Any]:
    """Paginated read-only list of GTFS bus routes with search and zero-trip flagging."""
    ql = q.strip().lower() if q and q.strip() else None
    matched: List[Dict[str, Any]] = []

    for r in knowledge_service.routes:
        rid = r.get("routeid")
        rno = str(r.get("rno") or "")
        stops = r.get("stops", [])
        trips = r.get("timetable", [])
        is_zero_trip = (rid in knowledge_service.zero_trip_route_ids) or (len(trips) == 0)

        if zero_trip_only is True and not is_zero_trip:
            continue
        if zero_trip_only is False and is_zero_trip:
            continue

        origin = stops[0].get("stationname", "") if stops else ""
        destination = stops[-1].get("stationname", "") if stops else ""

        if ql:
            haystack = f"{rid} {rno} {origin} {destination} {r.get('routename', '')}".lower()
            stop_match = any(ql in str(s.get("stationname", "")).lower() for s in stops)
            if ql not in haystack and not stop_match:
                continue

        matched.append({
            "route_id": rid,
            "routeid": rid,
            "rno": rno,
            "route_number": rno,
            "route_name": r.get("routename") or f"Route {rno}",
            "origin": origin,
            "destination": destination,
            "stops_count": len(stops),
            "trips_count": len(trips),
            "zero_trip": is_zero_trip,
        })

    total = len(matched)
    page = matched[int(offset): int(offset) + int(limit)]
    return {"items": page, "total": total, "limit": int(limit), "offset": int(offset)}


@router.get("/knowledge/routes/{route_id}")
async def get_knowledge_route_detail(
    route_id: int,
    current_user: Dict[str, Any] = Depends(require_roles(*ADMIN_ROLES)),
) -> Dict[str, Any]:
    """Read-only route detail including stops and timetable trips (handles zero-trip routes safely)."""
    r = knowledge_service.routes_by_id.get(route_id)
    if not r:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"GTFS route_id '{route_id}' not found")

    stops = knowledge_service.stops_by_route_id.get(route_id, [])
    trips = knowledge_service.trips_by_route_id.get(route_id, [])
    rno = str(r.get("rno") or "")
    is_zero_trip = (route_id in knowledge_service.zero_trip_route_ids) or (len(trips) == 0)

    return {
        "route": {
            "route_id": route_id,
            "routeid": route_id,
            "rno": rno,
            "route_number": rno,
            "route_name": r.get("routename") or f"Route {rno}",
            "stops_count": len(stops),
            "trips_count": len(trips),
            "zero_trip": is_zero_trip,
        },
        "stops": stops,
        "timetables": trips[:200],
        "trips_count": len(trips),
    }


@router.get("/knowledge/stops")
async def list_knowledge_stops(
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(require_roles(*ADMIN_ROLES)),
) -> Dict[str, Any]:
    """Read-only search and pagination over unique CityLinc GTFS bus stops."""
    stops_map: Dict[int, Dict[str, Any]] = {}
    for r in knowledge_service.routes:
        rno = str(r.get("rno") or "")
        for s in r.get("stops", []):
            sid = s.get("stationid")
            if sid is None:
                continue
            sid_int = int(sid)
            sname = (s.get("stationname") or s.get("displayname") or "").strip()
            entry = stops_map.get(sid_int)
            if not entry:
                stops_map[sid_int] = {
                    "station_id": sid_int,
                    "stop_name": sname,
                    "name": sname,
                    "display_name": s.get("displayname") or sname,
                    "routes": [rno] if rno else [],
                }
            elif rno and rno not in entry["routes"]:
                entry["routes"].append(rno)

    all_stops = sorted(stops_map.values(), key=lambda x: str(x["stop_name"]))
    if q and q.strip():
        ql = q.strip().lower()
        all_stops = [
            st for st in all_stops
            if ql in st["stop_name"].lower()
            or ql in str(st["display_name"]).lower()
            or ql in str(st["station_id"])
            or any(ql in rno.lower() for rno in st["routes"])
        ]

    total = len(all_stops)
    page = all_stops[int(offset): int(offset) + int(limit)]
    return {"items": page, "total": total, "limit": int(limit), "offset": int(offset)}


@router.get("/knowledge/timetables")
async def list_knowledge_timetables(
    route_id: Optional[int] = Query(default=None),
    rno: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(require_roles(*ADMIN_ROLES)),
) -> Dict[str, Any]:
    """Read-only timetable trips viewer filtered by route_id or rno."""
    if route_id is not None:
        trips = list(knowledge_service.trips_by_route_id.get(route_id, []))
    else:
        trips = list(knowledge_service.timetables)

    if rno and rno.strip():
        rno_u = rno.strip().upper()
        trips = [t for t in trips if str(t.get("rno") or "").upper() == rno_u]

    total = len(trips)
    page = trips[int(offset): int(offset) + int(limit)]
    return {"items": page, "total": total, "limit": int(limit), "offset": int(offset)}


@router.get("/knowledge/policies")
async def list_knowledge_policies(
    category: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(require_roles(*ADMIN_ROLES)),
) -> Dict[str, Any]:
    """Read-only curated policies viewer from HybridPolicyEngine with bounded pagination."""
    items = [_unfreeze(p) for p in hybrid_policy_engine.policies]
    if category and category.strip():
        cat_l = category.strip().lower()
        items = [p for p in items if str(p.get("category", "")).lower() == cat_l]
    if q and q.strip():
        ql = q.strip().lower()
        items = [p for p in items if ql in json.dumps(p, ensure_ascii=False).lower()]

    total = len(items)
    paged = items[offset : offset + limit]
    return {
        "items": paged,
        "total": total,
        "limit": limit,
        "offset": offset,
        "generation_id": hybrid_policy_engine.current_generation_id,
    }


@router.get("/knowledge/fares")
async def get_knowledge_fares(
    current_user: Dict[str, Any] = Depends(require_roles(*ADMIN_ROLES)),
) -> Dict[str, Any]:
    """Read-only CityLinc 32-stage fare tariff slabs and bus passes."""
    slabs: List[Dict[str, Any]] = []
    prev_km = 0.0
    for idx, (max_km, adult_inr, child_inr) in enumerate(_fare_service.TARIFF_SLABS, start=1):
        slabs.append({
            "stage": idx,
            "min_km": prev_km,
            "max_km": max_km,
            "adult_fare_inr": adult_inr,
            "child_fare_inr": child_inr,
        })
        prev_km = max_km

    # Stage 32 (> 62 km) ceiling slab
    slabs.append({
        "stage": 32,
        "min_km": 62.0,
        "max_km": None,
        "adult_fare_inr": 90,
        "child_fare_inr": 45,
        "rule": "Base Rs 90 + Rs 30 per additional 10 km",
    })

    return {
        "tariff_version": _fare_service.TARIFF_VERSION,
        "tariff_status": _fare_service.TARIFF_STATUS,
        "daily_pass_inr": _fare_service.DAILY_PASS_INR,
        "slabs_count": len(slabs),
        "slabs": slabs,
        "bus_passes": knowledge_service.bus_passes,
    }
