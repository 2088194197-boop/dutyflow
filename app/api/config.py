"""M3 变更冻结窗口与人工覆盖 API（写操作仅管理员 admin）。"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from ..db import get_db
from ..services.change_window import (
    OVERRIDE_MODES,
    ChangeWindowError,
    clear_override,
    evaluate_change_window,
    list_overrides,
    set_override,
)
from ..services.users import ROLE_ADMIN
from ..webmeta import actor_for, client_ip, require_role

router = APIRouter(prefix="/api/v1/config", tags=["config"])


class OverrideBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    effective_date: Optional[str] = Field(default=None, max_length=10)
    mode: str = Field(min_length=1, max_length=16)
    note: Optional[str] = Field(default=None, max_length=255)


def _window_payload(db: Session) -> Dict[str, Any]:
    status = evaluate_change_window(db)
    data = status.to_dict()
    data["overrides"] = [item.to_dict() for item in list_overrides(db)]
    return data


@router.get("/change-window")
def get_change_window(db: Session = Depends(get_db)) -> Dict[str, Any]:
    """当前冻结状态 + 未来 14 天的人工覆盖（任何登录用户可读）。"""
    return _window_payload(db)


@router.put("/change-window/override")
def put_override(
    request: Request,
    payload: OverrideBody,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """设置/更新某日人工覆盖（仅 admin）；写审计 config.change_window_override。"""
    require_role(request, ROLE_ADMIN)
    try:
        view = set_override(
            db,
            effective_date=payload.effective_date,
            mode=payload.mode,
            note=payload.note,
            actor=actor_for(request),
            ip=client_ip(request),
        )
    except ChangeWindowError as exc:
        raise HTTPException(status_code=400, detail=f"invalid_override: {exc}") from exc
    return {"override": view.to_dict(), "change_window": _window_payload(db)}


@router.delete("/change-window/override")
def delete_override(
    request: Request,
    effective_date: Optional[str] = Query(default=None, max_length=10),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """清除某日人工覆盖（仅 admin；缺省=今天 CST）；写审计 config.change_window_clear。"""
    require_role(request, ROLE_ADMIN)
    try:
        cleared = clear_override(
            db,
            effective_date=effective_date,
            actor=actor_for(request),
            ip=client_ip(request),
        )
    except ChangeWindowError as exc:
        raise HTTPException(status_code=400, detail=f"invalid_override: {exc}") from exc
    return {"cleared": cleared, "change_window": _window_payload(db)}
