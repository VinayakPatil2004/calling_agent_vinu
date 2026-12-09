"""
Admin Bus Pass Appointment Booking Routes (/api/admin/pass-centers*, /pass-slots*, /bookings*).
Protected by HS256 JWT authentication, RBAC role validation, and append-only audit logging.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from backend.app.core.admin_auth import (
    mask_pii_text,
    record_admin_audit_log,
    require_roles,
    sanitize_csv_row,
)
from backend.app.core.metrics import runtime_metrics
from backend.app.services.pass_booking_service import (
    BookingDomainError,
    PASS_CATEGORIES,
    pass_booking_service,
)

router = APIRouter(tags=["Admin Pass Bookings"])

_READ_ROLES = ("SUPER_ADMIN", "OPERATIONS_MANAGER", "AUDITOR_READ_ONLY")
_WRITE_ROLES = ("SUPER_ADMIN", "OPERATIONS_MANAGER")


def _domain_error_response(err: BookingDomainError) -> JSONResponse:
    return JSONResponse(
        status_code=err.status_code,
        content={"detail": err.message, "code": err.code},
        headers={"X-Error-Code": err.code},
    )


def _sanitize_booking_output(booking: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(booking)
    if out.get("notes"):
        out["notes"] = mask_pii_text(str(out["notes"]))
    if out.get("cancellation_reason"):
        out["cancellation_reason"] = mask_pii_text(str(out["cancellation_reason"]))
    if isinstance(out.get("history"), list):
        clean_hist = []
        for h in out["history"]:
            hc = dict(h)
            if hc.get("notes"):
                hc["notes"] = mask_pii_text(str(hc["notes"]))
            clean_hist.append(hc)
        out["history"] = clean_hist
    return out


# =============================================================================
# Request Schemas
# =============================================================================

class PassCenterCreateRequest(BaseModel):
    code: str = Field(..., min_length=2, max_length=32)
    name: str = Field(..., min_length=2, max_length=120)
    address: str = Field(..., min_length=2, max_length=300)
    contact_number: Optional[str] = Field(default=None, max_length=32)
    is_active: bool = Field(default=True)
    open_time: str = Field(default="09:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    close_time: str = Field(default="17:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    working_days: List[int] = Field(default=[0, 1, 2, 3, 4, 5])
    slot_duration_minutes: int = Field(default=30, ge=5, le=480)
    default_slot_capacity: int = Field(default=10, ge=1, le=1000)


class PassCenterUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    address: Optional[str] = Field(default=None, min_length=2, max_length=300)
    contact_number: Optional[str] = Field(default=None, max_length=32)
    is_active: Optional[bool] = None
    open_time: Optional[str] = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    close_time: Optional[str] = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    working_days: Optional[List[int]] = None
    slot_duration_minutes: Optional[int] = Field(default=None, ge=5, le=480)
    default_slot_capacity: Optional[int] = Field(default=None, ge=1, le=1000)


class SlotGenerateRequest(BaseModel):
    center_id: str = Field(..., min_length=1, max_length=64)
    date_from: str = Field(..., min_length=10, max_length=10)
    date_to: Optional[str] = Field(default=None, min_length=10, max_length=10)
    capacity: Optional[int] = Field(default=None, ge=1, le=1000)
    skip_existing: bool = Field(default=True)
    respect_working_days: bool = Field(default=True)


class SlotUpdateRequest(BaseModel):
    capacity: Optional[int] = Field(default=None, ge=1, le=1000)
    is_blocked: Optional[bool] = None


class BookingCreateRequest(BaseModel):
    center_id: str = Field(..., min_length=1, max_length=64)
    slot_id: str = Field(..., min_length=1, max_length=64)
    applicant_name: str = Field(..., min_length=2, max_length=120)
    applicant_phone: str = Field(..., min_length=10, max_length=20)
    pass_category: str = Field(..., min_length=2, max_length=40)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    call_id: Optional[str] = Field(default=None, max_length=120)
    source_channel: str = Field(default="admin_manual", max_length=32)
    language: str = Field(default="mr-IN", max_length=16)
    notes: Optional[str] = Field(default=None, max_length=1000)


class BookingCancelRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500)


class BookingRescheduleRequest(BaseModel):
    new_slot_id: str = Field(..., min_length=1, max_length=64)
    new_center_id: Optional[str] = Field(default=None, max_length=64)
    notes: Optional[str] = Field(default=None, max_length=1000)


class BookingStatusUpdateRequest(BaseModel):
    to_status: str = Field(..., min_length=2, max_length=32)
    notes: Optional[str] = Field(default=None, max_length=1000)
    reason: Optional[str] = Field(default=None, max_length=500)


# =============================================================================
# Pass Centers Endpoints
# =============================================================================

@router.get("/pass-centers")
async def list_pass_centers(
    is_active: Optional[bool] = Query(default=None),
    current_user: Dict[str, Any] = Depends(require_roles(*_READ_ROLES)),
) -> Dict[str, Any]:
    items = pass_booking_service.list_centers(is_active=is_active)
    return {"items": items, "total": len(items), "pass_categories": list(PASS_CATEGORIES)}


@router.post("/pass-centers", status_code=status.HTTP_201_CREATED)
async def create_pass_center(
    payload: PassCenterCreateRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_WRITE_ROLES)),
):
    try:
        center = pass_booking_service.create_center(
            code=payload.code,
            name=payload.name,
            address=payload.address,
            contact_number=payload.contact_number,
            is_active=payload.is_active,
            open_time=payload.open_time,
            close_time=payload.close_time,
            working_days=payload.working_days,
            slot_duration_minutes=payload.slot_duration_minutes,
            default_slot_capacity=payload.default_slot_capacity,
        )
    except BookingDomainError as err:
        return _domain_error_response(err)

    record_admin_audit_log(
        action="PASS_CENTER_CREATED",
        resource_type="pass_center",
        resource_id=center["center_id"],
        status_code=status.HTTP_201_CREATED,
        request=request,
        actor=current_user,
        details={"code": center["code"], "name": center["name"], "is_active": center["is_active"]},
    )
    return {"center": center}


@router.patch("/pass-centers/{center_id}")
async def update_pass_center(
    center_id: str,
    payload: PassCenterUpdateRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_WRITE_ROLES)),
):
    try:
        center = pass_booking_service.update_center(
            center_id,
            name=payload.name,
            address=payload.address,
            contact_number=payload.contact_number,
            is_active=payload.is_active,
            open_time=payload.open_time,
            close_time=payload.close_time,
            working_days=payload.working_days,
            slot_duration_minutes=payload.slot_duration_minutes,
            default_slot_capacity=payload.default_slot_capacity,
        )
    except BookingDomainError as err:
        return _domain_error_response(err)

    record_admin_audit_log(
        action="PASS_CENTER_UPDATED",
        resource_type="pass_center",
        resource_id=center["center_id"],
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        details={"code": center["code"], "is_active": center["is_active"]},
    )
    return {"center": center}


# =============================================================================
# Pass Slots Endpoints
# =============================================================================

@router.get("/pass-slots")
async def list_pass_slots(
    center_id: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    only_available: bool = Query(default=False),
    include_blocked: bool = Query(default=True),
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(require_roles(*_READ_ROLES)),
):
    try:
        return pass_booking_service.list_slots(
            center_id=center_id,
            date_from=date_from,
            date_to=date_to,
            only_available=only_available,
            include_blocked=include_blocked,
            limit=limit,
            offset=offset,
        )
    except BookingDomainError as err:
        return _domain_error_response(err)


@router.post("/pass-slots/generate", status_code=status.HTTP_201_CREATED)
async def generate_pass_slots(
    payload: SlotGenerateRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_WRITE_ROLES)),
):
    try:
        res = pass_booking_service.generate_slots(
            center_id=payload.center_id,
            date_from=payload.date_from,
            date_to=payload.date_to,
            capacity=payload.capacity,
            skip_existing=payload.skip_existing,
            respect_working_days=payload.respect_working_days,
        )
    except BookingDomainError as err:
        return _domain_error_response(err)

    record_admin_audit_log(
        action="PASS_SLOTS_GENERATED",
        resource_type="pass_slot",
        resource_id=payload.center_id,
        status_code=status.HTTP_201_CREATED,
        request=request,
        actor=current_user,
        details={
            "center_id": payload.center_id,
            "date_from": res["date_from"],
            "date_to": res["date_to"],
            "generated_count": res["generated_count"],
        },
    )
    return res


@router.patch("/pass-slots/{slot_id}")
async def update_pass_slot(
    slot_id: str,
    payload: SlotUpdateRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_WRITE_ROLES)),
):
    if payload.capacity is None and payload.is_blocked is None:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": "Provide capacity and/or is_blocked to update.", "code": "NO_CHANGES"},
        )
    try:
        slot = pass_booking_service.calculate_availability(slot_id)
        if payload.capacity is not None:
            slot = pass_booking_service.update_capacity(slot_id, payload.capacity)
        if payload.is_blocked is not None:
            slot = pass_booking_service.block_slot(slot_id, blocked=payload.is_blocked)
    except BookingDomainError as err:
        return _domain_error_response(err)

    record_admin_audit_log(
        action="PASS_SLOT_UPDATED",
        resource_type="pass_slot",
        resource_id=slot_id,
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        details={"capacity": slot["capacity"], "is_blocked": slot["is_blocked"]},
    )
    return {"slot": slot}


# =============================================================================
# Pass Bookings Endpoints
# =============================================================================

@router.get("/bookings/export")
async def export_bookings(
    format: str = Query(default="json", pattern="^(json|csv)$"),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    center_id: Optional[str] = Query(default=None),
    pass_category: Optional[str] = Query(default=None),
    source_channel: Optional[str] = Query(default=None),
    slot_date: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=5000, ge=1, le=5000),
    request: Request = None,
    current_user: Dict[str, Any] = Depends(require_roles(*_READ_ROLES)),
) -> Response:
    try:
        raw_items, total_matching = pass_booking_service.export_bookings(
            status=status_filter,
            center_id=center_id,
            pass_category=pass_category,
            source_channel=source_channel,
            slot_date=slot_date,
            date_from=date_from,
            date_to=date_to,
            q=q,
            limit=limit,
        )
    except BookingDomainError as err:
        return _domain_error_response(err)

    items = [_sanitize_booking_output(b) for b in raw_items]
    truncated = total_matching > len(items)

    record_admin_audit_log(
        action="PASS_BOOKINGS_EXPORTED",
        resource_type="pass_booking",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        details={"format": format, "count": len(items), "total_matching": total_matching, "truncated": truncated},
    )

    export_headers = {
        "X-Total-Count": str(total_matching),
        "X-Export-Truncated": "true" if truncated else "false",
    }

    if format == "csv":
        buf = io.StringIO()
        fieldnames = [
            "booking_id", "booking_ref", "applicant_name", "phone_masked",
            "pass_category", "center_code", "center_name", "slot_date",
            "start_time", "end_time", "status", "source_channel",
            "created_at", "confirmed_at", "completed_at", "cancelled_at",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in items:
            writer.writerow(sanitize_csv_row(row))
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="citylinc_pass_bookings.csv"',
                **export_headers,
            },
        )

    return Response(
        content=json.dumps(
            {
                "items": items,
                "total": len(items),
                "total_matching": total_matching,
                "truncated": truncated,
            },
            ensure_ascii=False,
            indent=2,
        ),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="citylinc_pass_bookings.json"',
            **export_headers,
        },
    )


@router.get("/bookings/stream")
async def stream_booking_events(
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_READ_ROLES)),
):
    """
    Authenticated Server-Sent Events (SSE) stream for live booking & slot updates.
    Uses Authorization: Bearer JWT (no tokens in query string).
    Multi-worker fanout bridges events via Redis Pub/Sub channel `citylinc:booking_events:v1`
    with automatic local fallback and frontend polling when Redis is unavailable.
    """
    loop = asyncio.get_running_loop()
    queue = pass_booking_service.event_broker.subscribe(loop)

    async def _event_generator():
        try:
            kpis = pass_booking_service.get_dashboard_kpis()
            init_payload = json.dumps(
                {
                    "event": "connected",
                    "kpis": kpis,
                    "booking_enabled": pass_booking_service.is_booking_enabled(),
                },
                ensure_ascii=False,
            )
            yield f"event: connected\ndata: {init_payload}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    ev = str(msg.get("event") or "booking.updated")
                    data_str = json.dumps(msg, ensure_ascii=False)
                    yield f"event: {ev}\ndata: {data_str}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            raise
        except Exception:
            runtime_metrics.inc_booking_sse_delivery_failure()
            raise
        finally:
            pass_booking_service.event_broker.unsubscribe(loop, queue)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/bookings")
async def list_bookings(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    center_id: Optional[str] = Query(default=None),
    pass_category: Optional[str] = Query(default=None),
    source_channel: Optional[str] = Query(default=None),
    slot_date: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(require_roles(*_READ_ROLES)),
):
    try:
        res = pass_booking_service.list_bookings(
            status=status_filter,
            center_id=center_id,
            pass_category=pass_category,
            source_channel=source_channel,
            slot_date=slot_date,
            date_from=date_from,
            date_to=date_to,
            q=q,
            limit=limit,
            offset=offset,
        )
        res["items"] = [_sanitize_booking_output(b) for b in res["items"]]
        return res
    except BookingDomainError as err:
        return _domain_error_response(err)


@router.post("/bookings", status_code=status.HTTP_201_CREATED)
async def create_booking(
    payload: BookingCreateRequest,
    request: Request,
    idempotency_key_header: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    current_user: Dict[str, Any] = Depends(require_roles(*_WRITE_ROLES)),
):
    eff_idem = idempotency_key_header or payload.idempotency_key
    try:
        booking = pass_booking_service.create_booking(
            center_id=payload.center_id,
            slot_id=payload.slot_id,
            applicant_name=payload.applicant_name,
            applicant_phone=payload.applicant_phone,
            pass_category=payload.pass_category,
            idempotency_key=eff_idem,
            call_id=payload.call_id,
            source_channel=payload.source_channel,
            phone_verified=False,
            language=payload.language,
            notes=payload.notes,
            actor_type="admin_user",
            actor_user_id=current_user["user_id"],
            actor_username=current_user["username"],
        )
    except BookingDomainError as err:
        return _domain_error_response(err)

    booking = _sanitize_booking_output(booking)
    if not booking.get("idempotent_replay"):
        record_admin_audit_log(
            action="PASS_BOOKING_CREATED",
            resource_type="pass_booking",
            resource_id=booking["booking_id"],
            status_code=status.HTTP_201_CREATED,
            request=request,
            actor=current_user,
            details={
                "booking_ref": booking["booking_ref"],
                "center_id": booking["center_id"],
                "slot_id": booking["slot_id"],
                "pass_category": booking["pass_category"],
                "phone_masked": booking["phone_masked"],
            },
        )
    return {"booking": booking}


@router.get("/bookings/{booking_id}")
async def get_booking_detail(
    booking_id: str,
    current_user: Dict[str, Any] = Depends(require_roles(*_READ_ROLES)),
):
    try:
        booking = _sanitize_booking_output(pass_booking_service.get_booking(booking_id))
        return {"booking": booking, "history": booking.get("history", [])}
    except BookingDomainError as err:
        return _domain_error_response(err)


@router.get("/bookings/{booking_id}/history")
async def get_booking_history(
    booking_id: str,
    current_user: Dict[str, Any] = Depends(require_roles(*_READ_ROLES)),
):
    try:
        items = pass_booking_service.get_booking_history(booking_id)
        for h in items:
            if h.get("notes"):
                h["notes"] = mask_pii_text(str(h["notes"]))
        return {"booking_id": booking_id, "items": items}
    except BookingDomainError as err:
        return _domain_error_response(err)


@router.post("/bookings/{booking_id}/cancel")
async def cancel_booking(
    booking_id: str,
    payload: BookingCancelRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_WRITE_ROLES)),
):
    try:
        booking = pass_booking_service.cancel_booking(
            booking_id,
            reason=payload.reason,
            actor_type="admin_user",
            actor_user_id=current_user["user_id"],
            actor_username=current_user["username"],
        )
    except BookingDomainError as err:
        return _domain_error_response(err)

    booking = _sanitize_booking_output(booking)
    record_admin_audit_log(
        action="PASS_BOOKING_CANCELLED",
        resource_type="pass_booking",
        resource_id=booking["booking_id"],
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        details={"booking_ref": booking["booking_ref"], "slot_id": booking["slot_id"]},
    )
    return {"booking": booking, "history": booking.get("history", [])}


@router.post("/bookings/{booking_id}/reschedule")
async def reschedule_booking(
    booking_id: str,
    payload: BookingRescheduleRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_WRITE_ROLES)),
):
    try:
        booking = pass_booking_service.reschedule_booking(
            booking_id,
            new_slot_id=payload.new_slot_id,
            new_center_id=payload.new_center_id,
            notes=payload.notes,
            actor_type="admin_user",
            actor_user_id=current_user["user_id"],
            actor_username=current_user["username"],
        )
    except BookingDomainError as err:
        return _domain_error_response(err)

    booking = _sanitize_booking_output(booking)
    record_admin_audit_log(
        action="PASS_BOOKING_RESCHEDULED",
        resource_type="pass_booking",
        resource_id=booking["booking_id"],
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        details={
            "booking_ref": booking["booking_ref"],
            "new_center_id": booking["center_id"],
            "new_slot_id": booking["slot_id"],
        },
    )
    return {"booking": booking, "history": booking.get("history", [])}


@router.patch("/bookings/{booking_id}/status")
async def update_booking_status(
    booking_id: str,
    payload: BookingStatusUpdateRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles(*_WRITE_ROLES)),
):
    try:
        booking = pass_booking_service.transition_booking_status(
            booking_id,
            to_status=payload.to_status,
            notes=payload.notes,
            reason=payload.reason,
            actor_type="admin_user",
            actor_user_id=current_user["user_id"],
            actor_username=current_user["username"],
        )
    except BookingDomainError as err:
        return _domain_error_response(err)

    booking = _sanitize_booking_output(booking)
    record_admin_audit_log(
        action="PASS_BOOKING_STATUS_UPDATED",
        resource_type="pass_booking",
        resource_id=booking["booking_id"],
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        details={"booking_ref": booking["booking_ref"], "to_status": booking["status"]},
    )
    return {"booking": booking, "history": booking.get("history", [])}
