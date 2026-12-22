import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from .api import audit, health, incidents, webhooks
from .config import get_settings
from .db import get_db
from .models import Alert, AuditLog, Incident, IncidentEvent

settings = get_settings()
logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info("DutyFlow starting: env=%s app=%s", settings.environment, settings.app_name)
    yield


app = FastAPI(
    title="DutyFlow",
    version="0.1.0",
    description="面向金融值班的可执行 Runbook 与应急审计平台（M1：告警→事故最小闭环）",
    lifespan=lifespan,
)

app.include_router(health.router)
app.include_router(webhooks.router)
app.include_router(incidents.router)
app.include_router(audit.router)

templates = Jinja2Templates(
    directory=str(Path(__file__).resolve().parent.parent / "templates")
)


def _format_dt(value) -> str:
    if value is None:
        return "—"
    return value.strftime("%Y-%m-%d %H:%M:%S")


templates.env.filters["dt"] = _format_dt


@app.get("/", response_class=HTMLResponse)
def console(request: Request, db: Session = Depends(get_db)):
    rows = list(
        db.execute(
            select(Incident).order_by(Incident.created_at.desc(), Incident.id.desc()).limit(100)
        )
        .scalars()
        .all()
    )
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "incidents": rows,
            "app_name": settings.app_name,
            "environment": settings.environment,
        },
    )


@app.get("/incidents/{incident_id}", response_class=HTMLResponse)
def incident_page(incident_id: int, request: Request, db: Session = Depends(get_db)):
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
    audit_rows = list(
        db.execute(
            select(AuditLog)
            .where(AuditLog.incident_id == incident_id)
            .order_by(AuditLog.id.asc())
        )
        .scalars()
        .all()
    )
    return templates.TemplateResponse(
        request=request,
        name="incident.html",
        context={
            "incident": incident,
            "alerts": alerts,
            "events": events,
            "audit_rows": audit_rows,
            "app_name": settings.app_name,
            "environment": settings.environment,
        },
    )

