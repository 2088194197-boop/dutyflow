from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..dedupe import get_dedupe_store
from ..schemas import HealthResponse

router = APIRouter(tags=["health"])


@router.get("/healthz", response_model=HealthResponse)
def healthz() -> HealthResponse:
    settings = get_settings()
    return HealthResponse(
        status="ok",
        app=settings.app_name,
        environment=settings.environment,
        checks={},
    )


@router.get("/readyz")
def readyz(db: Session = Depends(get_db)) -> JSONResponse:
    settings = get_settings()
    checks = {}
    try:
        db.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "error"

    store = get_dedupe_store()
    checks["dedupe"] = "ok" if store.ping() else "error"
    checks["dedupe_backend"] = settings.dedupe_backend

    healthy = checks["database"] == "ok" and checks["dedupe"] == "ok"
    payload = {
        "status": "ok" if healthy else "degraded",
        "app": settings.app_name,
        "environment": settings.environment,
        "checks": checks,
    }
    return JSONResponse(status_code=200 if healthy else 503, content=payload)
