import hmac
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..dedupe import get_dedupe_store
from ..schemas import AlertmanagerWebhook, WebhookResponse
from ..services.alert_ingest import IngestInProgress, ingest_alertmanager

router = APIRouter(prefix="/api/v1/webhooks", tags=["webhooks"])


def _check_webhook_token(authorization: Optional[str]) -> None:
    token = get_settings().webhook_token
    if not token:
        return
    expected = f"Bearer {token}"
    if authorization is None or not hmac.compare_digest(authorization, expected):
        raise HTTPException(
            status_code=401,
            detail="invalid or missing webhook bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


@router.post("/alertmanager", response_model=WebhookResponse)
def alertmanager_webhook(
    payload: AlertmanagerWebhook,
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(default=None),
) -> WebhookResponse:
    _check_webhook_token(authorization)
    settings = get_settings()
    try:
        return ingest_alertmanager(
            db,
            payload,
            get_dedupe_store(),
            settings.alert_dedupe_ttl_seconds,
        )
    except IngestInProgress as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
            headers={"Retry-After": "5"},
        ) from exc
