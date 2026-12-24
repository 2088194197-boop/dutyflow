from typing import List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Alert, AuditLog, Incident, IncidentEvent
from ..schemas import (
    AlertOut,
    AuditOut,
    IncidentActionRequest,
    IncidentDetail,
    IncidentEventOut,
    IncidentOut,
)
from ..services.incident_actions import (
    IncidentNotFound,
    TransitionConflict,
    acknowledge_incident,
    resolve_incident,
)
from ..services.users import ROLE_ADMIN, ROLE_REQUESTER
from ..webmeta import actor_for, client_ip, require_role

router = APIRouter(prefix="/api/v1/incidents", tags=["incidents"])


def _build_detail(db: Session, incident: Incident) -> IncidentDetail:
    incident_id = incident.id
    alerts = list(
        db.execute(
            select(Alert).where(Alert.incident_id == incident_id).order_by(Alert.id.asc())
        )
        .scalars()
        .all()
    )
    events = list(
        db.execute(
            select(IncidentEvent)
            .where(IncidentEvent.incident_id == incident_id)
            .order_by(IncidentEvent.id.asc())
        )
        .scalars()
        .all()
    )
    audit = list(
        db.execute(
            select(AuditLog)
            .where(AuditLog.incident_id == incident_id)
            .order_by(AuditLog.id.asc())
        )
        .scalars()
        .all()
    )
    return IncidentDetail(
        **IncidentOut.model_validate(incident).model_dump(),
        alerts=[AlertOut.model_validate(item) for item in alerts],
        events=[IncidentEventOut.model_validate(item) for item in events],
        audit=[AuditOut.model_validate(item) for item in audit],
    )


@router.get("", response_model=List[IncidentOut])
def list_incidents(
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> List[Incident]:
    return list(
        db.execute(
            select(Incident)
            .order_by(Incident.created_at.desc(), Incident.id.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )


@router.get("/{incident_id}", response_model=IncidentDetail)
def get_incident(incident_id: int, db: Session = Depends(get_db)) -> IncidentDetail:
    incident = db.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="incident not found")
    return _build_detail(db, incident)


def _run_action(
    db: Session,
    incident_id: int,
    request: Request,
    payload: Optional[IncidentActionRequest],
    action: str,
) -> IncidentDetail:
    note = payload.note if payload is not None else None
    actor = actor_for(request)
    ip = client_ip(request)
    require_role(request, ROLE_REQUESTER, ROLE_ADMIN)
    fn = acknowledge_incident if action == "acknowledge" else resolve_incident
    try:
        incident = fn(db, incident_id, actor=actor, note=note, ip=ip)
    except IncidentNotFound as exc:
        raise HTTPException(status_code=404, detail="incident not found") from exc
    except TransitionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _build_detail(db, incident)


@router.post("/{incident_id}/acknowledge", response_model=IncidentDetail)
def acknowledge(
    incident_id: int,
    request: Request,
    payload: Optional[IncidentActionRequest] = Body(default=None),
    db: Session = Depends(get_db),
) -> IncidentDetail:
    """值班员确认接手：open -> acknowledged。"""
    return _run_action(db, incident_id, request, payload, "acknowledge")


@router.post("/{incident_id}/resolve", response_model=IncidentDetail)
def resolve(
    incident_id: int,
    request: Request,
    payload: Optional[IncidentActionRequest] = Body(default=None),
    db: Session = Depends(get_db),
) -> IncidentDetail:
    """值班员标记事故恢复：open/acknowledged -> resolved。"""
    return _run_action(db, incident_id, request, payload, "resolve")
