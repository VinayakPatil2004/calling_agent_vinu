"""
Admin Case Management Routes (Modules 3 & 7):
- Module 3: Complaint Management (/api/admin/complaints*)
  Strict 6-stage lifecycle: NEW -> UNDER_REVIEW -> ASSIGNED -> IN_PROGRESS -> RESOLVED -> CLOSED
- Module 7: Operational Incident Management (/api/admin/incidents*)
  Strict 5-stage lifecycle: OPEN -> INVESTIGATING -> MITIGATED -> RESOLVED -> CLOSED
"""
from __future__ import annotations

import csv
import io
import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from backend.app.core.admin_auth import (
    mask_caller_identifier,
    mask_pii_text,
    record_admin_audit_log,
    require_roles,
    sanitize_csv_row,
)
from backend.app.database.call_storage import call_storage

router = APIRouter(tags=["Admin Complaints & Incidents"])


# =============================================================================
# Helpers
# =============================================================================

def _sanitize_complaint(cmp_obj: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(cmp_obj)
    if out.get("caller_masked") is not None:
        out["caller_masked"] = mask_caller_identifier(str(out["caller_masked"]))
    for txt_k in ("title", "description", "resolution_notes"):
        if out.get(txt_k):
            out[txt_k] = mask_pii_text(str(out[txt_k]))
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

class ComplaintCreateRequest(BaseModel):
    call_id: Optional[str] = Field(default=None, max_length=120)
    caller_masked: Optional[str] = Field(default=None, max_length=64)
    category: str = Field(..., min_length=1, max_length=64)
    priority: str = Field(default="MEDIUM", min_length=1, max_length=24)
    title: str = Field(..., min_length=1, max_length=240)
    description: str = Field(..., min_length=1, max_length=4000)
    route_number: Optional[str] = Field(default=None, max_length=32)
    stop_name: Optional[str] = Field(default=None, max_length=160)
    assigned_to_user_id: Optional[str] = Field(default=None, max_length=64)


class ComplaintTransitionRequest(BaseModel):
    to_status: str = Field(..., min_length=2, max_length=32)
    notes: Optional[str] = Field(default=None, max_length=2000)
    resolution_notes: Optional[str] = Field(default=None, max_length=2000)
    assigned_to_user_id: Optional[str] = Field(default=None, max_length=64)


class ComplaintAssignRequest(BaseModel):
    assigned_to_user_id: str = Field(..., min_length=1, max_length=64)
    notes: Optional[str] = Field(default=None, max_length=1000)


class ComplaintCommentRequest(BaseModel):
    notes: str = Field(..., min_length=1, max_length=2000)


class IncidentCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=240)
    description: str = Field(..., min_length=1, max_length=4000)
    severity: str = Field(..., min_length=2, max_length=16)
    subsystem: str = Field(..., min_length=1, max_length=64)
    assigned_to_user_id: Optional[str] = Field(default=None, max_length=64)


class IncidentUpdateRequest(BaseModel):
    status: Optional[str] = Field(default=None, max_length=32)
    severity: Optional[str] = Field(default=None, max_length=16)
    assigned_to_user_id: Optional[str] = Field(default=None, max_length=64)
    resolution_summary: Optional[str] = Field(default=None, max_length=2000)
    note: Optional[str] = Field(default=None, max_length=2000)


class IncidentNoteRequest(BaseModel):
    note: str = Field(..., min_length=1, max_length=2000)


# =============================================================================
# Module 3: Complaint Management Endpoints
# =============================================================================

@router.get("/complaints/export")
async def export_complaints(
    format: str = Query(default="json", pattern="^(json|csv)$"),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    category: Optional[str] = Query(default=None),
    priority: Optional[str] = Query(default=None),
    sla_breached: Optional[bool] = Query(default=None),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=5000, ge=1, le=5000),
    request: Request = None,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "COMPLAINT_OFFICER", "AUDITOR_READ_ONLY")
    ),
) -> Response:
    """Exports complaints in JSON or CSV with PII masking, q filter parity, and truncation metadata."""
    res = call_storage.list_complaints(
        status=status_filter,
        category=category,
        priority=priority,
        sla_breached=sla_breached,
        q=q,
        limit=limit,
        offset=0,
    )
    items = [_sanitize_complaint(c) for c in res.get("items", [])]
    total_matching = int(res.get("total", len(items)))
    truncated = total_matching > len(items)

    record_admin_audit_log(
        action="COMPLAINTS_EXPORTED",
        resource_type="complaint",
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
            "complaint_id", "ticket_number", "call_id", "caller_masked",
            "category", "priority", "status", "title", "route_number",
            "stop_name", "assigned_to_user_id", "sla_due_at", "sla_breached",
            "created_at", "updated_at", "resolved_at", "closed_at",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in items:
            writer.writerow(sanitize_csv_row(row))
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="citylinc_complaints.csv"',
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
            "Content-Disposition": 'attachment; filename="citylinc_complaints.json"',
            **export_headers,
        },
    )


@router.get("/complaints")
async def list_complaints(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    category: Optional[str] = Query(default=None),
    priority: Optional[str] = Query(default=None),
    assigned_to_user_id: Optional[str] = Query(default=None),
    sla_breached: Optional[bool] = Query(default=None),
    q: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "COMPLAINT_OFFICER", "AUDITOR_READ_ONLY")
    ),
) -> Dict[str, Any]:
    """Lists complaints with status/category/priority/SLA filtering and pagination."""
    try:
        res = call_storage.list_complaints(
            status=status_filter,
            category=category,
            priority=priority,
            assigned_to_user_id=assigned_to_user_id,
            sla_breached=sla_breached,
            q=q,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    res["items"] = [_sanitize_complaint(c) for c in res.get("items", [])]
    return res


@router.post("/complaints", status_code=status.HTTP_201_CREATED)
async def create_complaint(
    payload: ComplaintCreateRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "COMPLAINT_OFFICER")
    ),
) -> Dict[str, Any]:
    """Creates a new citizen complaint with SLA target, initial history, and masked caller PII."""
    safe_caller = mask_caller_identifier(payload.caller_masked) if payload.caller_masked else None
    try:
        created = call_storage.create_complaint(
            call_id=payload.call_id,
            caller_masked=safe_caller,
            category=payload.category,
            priority=payload.priority,
            title=mask_pii_text(payload.title),
            description=mask_pii_text(payload.description),
            route_number=payload.route_number,
            stop_name=payload.stop_name,
            assigned_to_user_id=payload.assigned_to_user_id,
            created_by_user_id=current_user["user_id"],
            created_by_username=current_user["username"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    sanitized = _sanitize_complaint(created)
    record_admin_audit_log(
        action="COMPLAINT_CREATED",
        resource_type="complaint",
        status_code=status.HTTP_201_CREATED,
        request=request,
        actor=current_user,
        resource_id=sanitized["complaint_id"],
        details={
            "ticket_number": sanitized["ticket_number"],
            "category": sanitized["category"],
            "priority": sanitized["priority"],
            "call_id": sanitized.get("call_id"),
        },
    )
    return {"complaint": sanitized, "history": sanitized.get("history", [])}


@router.get("/complaints/{complaint_id}")
async def get_complaint_detail(
    complaint_id: str,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "COMPLAINT_OFFICER", "AUDITOR_READ_ONLY")
    ),
) -> Dict[str, Any]:
    """Returns full complaint detail and immutable action history."""
    cmp_obj = call_storage.get_complaint_detail(complaint_id)
    if not cmp_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Complaint '{complaint_id}' not found")
    sanitized = _sanitize_complaint(cmp_obj)
    return {"complaint": sanitized, "history": sanitized.get("history", [])}


@router.patch("/complaints/{complaint_id}/transition")
async def transition_complaint_status(
    complaint_id: str,
    payload: ComplaintTransitionRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "COMPLAINT_OFFICER")
    ),
) -> Dict[str, Any]:
    """Enforces valid 6-stage lifecycle transition on a complaint and records immutable history."""
    try:
        updated = call_storage.transition_complaint(
            complaint_id=complaint_id,
            to_status=payload.to_status,
            actor_user_id=current_user["user_id"],
            actor_username=current_user["username"],
            notes=mask_pii_text(payload.notes) if payload.notes else None,
            resolution_notes=mask_pii_text(payload.resolution_notes) if payload.resolution_notes else None,
            assigned_to_user_id=payload.assigned_to_user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Complaint '{complaint_id}' not found")

    sanitized = _sanitize_complaint(updated)
    record_admin_audit_log(
        action="COMPLAINT_TRANSITIONED",
        resource_type="complaint",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id=complaint_id,
        details={"to_status": sanitized["status"], "ticket_number": sanitized["ticket_number"]},
    )
    return {"complaint": sanitized, "history": sanitized.get("history", [])}


@router.post("/complaints/{complaint_id}/assign")
async def assign_complaint(
    complaint_id: str,
    payload: ComplaintAssignRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "COMPLAINT_OFFICER")
    ),
) -> Dict[str, Any]:
    """Assigns a complaint to a verified admin user and records complaint history."""
    try:
        updated = call_storage.assign_complaint(
            complaint_id=complaint_id,
            assigned_to_user_id=payload.assigned_to_user_id,
            actor_user_id=current_user["user_id"],
            actor_username=current_user["username"],
            notes=mask_pii_text(payload.notes) if payload.notes else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Complaint '{complaint_id}' not found")

    sanitized = _sanitize_complaint(updated)
    record_admin_audit_log(
        action="COMPLAINT_ASSIGNED",
        resource_type="complaint",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id=complaint_id,
        details={"assigned_to_user_id": payload.assigned_to_user_id},
    )
    return {"complaint": sanitized, "history": sanitized.get("history", [])}


@router.post("/complaints/{complaint_id}/comments", status_code=status.HTTP_201_CREATED)
async def add_complaint_comment(
    complaint_id: str,
    payload: ComplaintCommentRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "COMPLAINT_OFFICER")
    ),
) -> Dict[str, Any]:
    """Appends an officer comment to immutable complaint_history."""
    try:
        updated = call_storage.add_complaint_comment(
            complaint_id=complaint_id,
            notes=mask_pii_text(payload.notes),
            actor_user_id=current_user["user_id"],
            actor_username=current_user["username"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Complaint '{complaint_id}' not found")

    sanitized = _sanitize_complaint(updated)
    record_admin_audit_log(
        action="COMPLAINT_COMMENTED",
        resource_type="complaint",
        status_code=status.HTTP_201_CREATED,
        request=request,
        actor=current_user,
        resource_id=complaint_id,
        details={"ticket_number": sanitized["ticket_number"]},
    )
    return {"complaint": sanitized, "history": sanitized.get("history", [])}


# =============================================================================
# Module 7: Operational Incident Management Endpoints
# =============================================================================

@router.get("/incidents")
async def list_incidents(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    severity: Optional[str] = Query(default=None),
    subsystem: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "SYSTEM_OPERATOR", "AUDITOR_READ_ONLY")
    ),
) -> Dict[str, Any]:
    """Lists operational incidents with status/severity/subsystem filtering."""
    return call_storage.list_incidents(
        status=status_filter,
        severity=severity,
        subsystem=subsystem,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.post("/incidents", status_code=status.HTTP_201_CREATED)
async def create_incident(
    payload: IncidentCreateRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "SYSTEM_OPERATOR")
    ),
) -> Dict[str, Any]:
    """Creates a new operational incident with SEV-1..SEV-4 severity validation."""
    try:
        created = call_storage.create_incident(
            title=mask_pii_text(payload.title),
            description=mask_pii_text(payload.description),
            severity=payload.severity,
            subsystem=payload.subsystem,
            assigned_to_user_id=payload.assigned_to_user_id,
            created_by_user_id=current_user["user_id"],
            created_by_username=current_user["username"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    record_admin_audit_log(
        action="INCIDENT_CREATED",
        resource_type="incident",
        status_code=status.HTTP_201_CREATED,
        request=request,
        actor=current_user,
        resource_id=created["incident_id"],
        details={
            "incident_number": created["incident_number"],
            "severity": created["severity"],
            "subsystem": created["subsystem"],
        },
    )
    return {"incident": created, "updates": created.get("updates", [])}


@router.get("/incidents/{incident_id}")
async def get_incident_detail(
    incident_id: str,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "SYSTEM_OPERATOR", "AUDITOR_READ_ONLY")
    ),
) -> Dict[str, Any]:
    """Returns full incident details and chronological update timeline."""
    inc = call_storage.get_incident_detail(incident_id)
    if not inc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Incident '{incident_id}' not found")
    return {"incident": inc, "updates": inc.get("updates", [])}


@router.patch("/incidents/{incident_id}")
async def update_incident(
    incident_id: str,
    payload: IncidentUpdateRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "SYSTEM_OPERATOR")
    ),
) -> Dict[str, Any]:
    """Updates incident lifecycle status, severity, assignee, or resolution summary."""
    prev = call_storage.get_incident_detail(incident_id)
    try:
        updated = call_storage.update_incident(
            incident_id=incident_id,
            status=payload.status,
            severity=payload.severity,
            assigned_to_user_id=payload.assigned_to_user_id,
            resolution_summary=mask_pii_text(payload.resolution_summary) if payload.resolution_summary else None,
            note=mask_pii_text(payload.note) if payload.note else None,
            actor_user_id=current_user["user_id"],
            actor_username=current_user["username"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Incident '{incident_id}' not found")

    record_admin_audit_log(
        action="INCIDENT_UPDATED",
        resource_type="incident",
        status_code=status.HTTP_200_OK,
        request=request,
        actor=current_user,
        resource_id=incident_id,
        details={
            "incident_number": updated["incident_number"],
            "status": updated["status"],
            "previous_severity": prev.get("severity") if prev else None,
            "severity": updated["severity"],
            "previous_assigned_to_user_id": prev.get("assigned_to_user_id") if prev else None,
            "assigned_to_user_id": updated.get("assigned_to_user_id"),
        },
    )
    return {"incident": updated, "updates": updated.get("updates", [])}


@router.post("/incidents/{incident_id}/updates", status_code=status.HTTP_201_CREATED)
async def add_incident_update(
    incident_id: str,
    payload: IncidentNoteRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("SUPER_ADMIN", "OPERATIONS_MANAGER", "SYSTEM_OPERATOR")
    ),
) -> Dict[str, Any]:
    """Appends an operational update entry to incident_updates timeline."""
    try:
        updated = call_storage.add_incident_update(
            incident_id=incident_id,
            note=mask_pii_text(payload.note),
            actor_user_id=current_user["user_id"],
            actor_username=current_user["username"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Incident '{incident_id}' not found")

    record_admin_audit_log(
        action="INCIDENT_UPDATE_ADDED",
        resource_type="incident",
        status_code=status.HTTP_201_CREATED,
        request=request,
        actor=current_user,
        resource_id=incident_id,
        details={"incident_number": updated["incident_number"]},
    )
    return {"incident": updated, "updates": updated.get("updates", [])}
