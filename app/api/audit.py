from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..audit import verify_audit_chain
from ..db import get_db
from ..schemas import AuditVerifyResponse

router = APIRouter(prefix="/api/v1/audit", tags=["audit"])


@router.get("/verify", response_model=AuditVerifyResponse)
def verify_audit(db: Session = Depends(get_db)) -> AuditVerifyResponse:
    valid, entries, broken_at, reason = verify_audit_chain(db)
    return AuditVerifyResponse(
        valid=valid, entries=entries, broken_at=broken_at, reason=reason
    )
