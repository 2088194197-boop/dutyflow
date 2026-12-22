from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Alert, AuditLog, Incident, IncidentEvent
from ..schemas import (
    AlertOut,
    AuditOut,
    IncidentDetail,
    IncidentEventOut,
    IncidentOut,
)

router = APIRouter(prefix="/api/v1/incidents", tags=["incidents"])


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
