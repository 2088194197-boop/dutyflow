from typing import List

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Notification
from ..schemas import NotificationOut

router = APIRouter(prefix="/api/v1/notifications", tags=["notifications"])


@router.get("", response_model=List[NotificationOut])
def list_notifications(
    limit: int = Query(default=50, ge=1, le=100),
    db: Session = Depends(get_db),
) -> List[Notification]:
    """模拟值班群通知记录（由 notifier 消费者幂等落库）。需要登录。"""
    return list(
        db.execute(select(Notification).order_by(Notification.id.desc()).limit(limit))
        .scalars()
        .all()
    )

