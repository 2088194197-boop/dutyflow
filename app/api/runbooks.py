"""M3 Runbook / 审批 / 执行请求 API（全部需要登录；写操作按角色校验）。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Incident, RunbookApproval, RunbookRun
from ..runbooks import RunbookLoadError, get_runbooks
from ..services.runbook_workflow import (
    RISK_LABELS,
    STATUS_LABELS,
    RunbookError,
    approve_run,
    execute_run,
    plan_run,
    reject_run,
    request_approval,
    expire_stale_runs,
    run_to_dict,
)
from ..services.users import ROLE_ADMIN, ROLE_APPROVER, ROLE_REQUESTER, permissions_for
from ..webmeta import actor_for, client_ip, current_username, require_role

router = APIRouter(prefix="/api/v1", tags=["runbooks"])


class PlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    runbook_name: str = Field(min_length=3, max_length=64)


class RequestApprovalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: Optional[str] = Field(default=None, max_length=300)
    break_glass_reason: Optional[str] = Field(default=None, max_length=300)


class ApprovalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: Optional[str] = Field(default=None, max_length=300)


class ExecuteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: Optional[str] = Field(default=None, max_length=300)


def _http(exc: RunbookError) -> HTTPException:
    return HTTPException(status_code=exc.http_status, detail=exc.detail())


def _runbook_list_payload() -> Dict[str, Any]:
    from ..config import get_settings

    settings = get_settings()
    try:
        runbooks = get_runbooks()
    except RunbookLoadError as exc:
        raise HTTPException(status_code=503, detail=f"runbook_unavailable: {exc}") from exc
    items = []
    for runbook in runbooks.values():
        data = runbook.to_dict()
        data["risk_label"] = RISK_LABELS.get(data["risk"], data["risk"])
        items.append(data)
    return {
        "runbooks": items,
        "approval_quorum": settings.approval_quorum,
        "approval_ttl_seconds": settings.approval_ttl_seconds,
    }


def _run_payload(db: Session, request: Request, run: RunbookRun) -> Dict[str, Any]:
    data = run_to_dict(db, run, include_snapshot=True)
    perms = permissions_for(getattr(request.state, "role", ""))
    username = current_username(request)
    actor = f"user:{username}"[:64]
    voted = any(item["approver"] == actor for item in data["approvals"])
    is_owner = actor in (run.requested_by, run.created_by)
    data["can"] = {
        "request_approval": bool(perms["plan"] and run.status == "planned"),
        "approve": bool(
            perms["approve"]
            and run.status == "pending_approval"
            and not is_owner
            and not voted
        ),
        "reject": bool(
            perms["approve"]
            and run.status == "pending_approval"
            and not is_owner
            and not voted
        ),
        "execute": bool(perms["operate"] and run.status == "approved"),
    }
    data["statuses"] = STATUS_LABELS
    return data


def _load_run(db: Session, run_id: int, request: Request) -> Dict[str, Any]:
    expire_stale_runs(db)
    run = db.get(RunbookRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="runbook_run_not_found: 处置计划不存在。")
    return _run_payload(db, request, run)


# --------------------------------------------------------------------------- catalog


@router.get("/runbooks")
def list_runbooks() -> Dict[str, Any]:
    """列出全部已校验的 Runbook 定义（含步骤、验证、回滚与快照哈希）。"""
    return _runbook_list_payload()


@router.get("/runbooks/{runbook_name}")
def get_runbook(runbook_name: str) -> Dict[str, Any]:
    try:
        runbooks = get_runbooks()
    except RunbookLoadError as exc:
        raise HTTPException(status_code=503, detail=f"runbook_unavailable: {exc}") from exc
    runbook = runbooks.get(runbook_name)
    if runbook is None:
        raise HTTPException(
            status_code=404, detail=f"runbook_not_found: 未找到 Runbook：{runbook_name}"
        )
    data = runbook.to_dict()
    data["risk_label"] = RISK_LABELS.get(data["risk"], data["risk"])
    return data


# --------------------------------------------------------------------------- plan


@router.post("/incidents/{incident_id}/runbooks/{runbook_name}/plan", status_code=201)
def create_plan(
    incident_id: int,
    runbook_name: str,
    request: Request,
    payload: Optional[PlanRequest] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """为事故生成 dry-run 处置计划（planned）；需要 requester 或 admin。"""
    require_role(request, ROLE_REQUESTER, ROLE_ADMIN)
    try:
        run = plan_run(
            db,
            incident_id=incident_id,
            runbook_name=runbook_name,
            actor=actor_for(request),
            ip=client_ip(request),
        )
        return _run_payload(db, request, run)
    except RunbookError as exc:
        raise _http(exc) from exc


# --------------------------------------------------------------------------- runs


@router.get("/runbook-runs")
def list_runbook_runs(
    request: Request,
    incident_id: Optional[int] = Query(default=None, ge=1),
    status: Optional[str] = Query(default=None, max_length=32),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    expire_stale_runs(db)
    stmt = select(RunbookRun).order_by(RunbookRun.id.desc()).limit(limit)
    if incident_id is not None:
        stmt = stmt.where(RunbookRun.incident_id == incident_id)
    if status:
        stmt = stmt.where(RunbookRun.status == status)
    runs = list(db.execute(stmt).scalars().all())
    return {"runs": [_run_payload(db, request, run) for run in runs], "count": len(runs)}


@router.get("/runbook-runs/{run_id}")
def get_runbook_run(run_id: int, request: Request, db: Session = Depends(get_db)) -> Dict[str, Any]:
    return _load_run(db, run_id, request)


# --------------------------------------------------------------------------- transitions


@router.post("/runbook-runs/{run_id}/request-approval")
def request_approval_endpoint(
    run_id: int,
    request: Request,
    payload: Optional[RequestApprovalBody] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """提交四眼审批（planned -> pending_approval）；冻结窗口内 destructive 必须带 break_glass_reason。"""
    require_role(request, ROLE_REQUESTER, ROLE_ADMIN)
    body = payload or RequestApprovalBody()
    try:
        run = request_approval(
            db,
            run_id=run_id,
            actor=actor_for(request),
            note=body.note,
            break_glass_reason=body.break_glass_reason,
            ip=client_ip(request),
        )
        return _run_payload(db, request, run)
    except RunbookError as exc:
        raise _http(exc) from exc


@router.post("/runbook-runs/{run_id}/approve")
def approve_run_endpoint(
    run_id: int,
    request: Request,
    payload: Optional[ApprovalBody] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """审批通过一票（approver/admin；申请人/创建人不能自审）。"""
    require_role(request, ROLE_APPROVER, ROLE_ADMIN)
    body = payload or ApprovalBody()
    try:
        run = approve_run(
            db,
            run_id=run_id,
            actor=actor_for(request),
            note=body.note,
            ip=client_ip(request),
        )
        return _run_payload(db, request, run)
    except RunbookError as exc:
        raise _http(exc) from exc


@router.post("/runbook-runs/{run_id}/reject")
def reject_run_endpoint(
    run_id: int,
    request: Request,
    payload: Optional[ApprovalBody] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """驳回待审批计划（approver/admin；申请人/创建人不能自审）。"""
    require_role(request, ROLE_APPROVER, ROLE_ADMIN)
    body = payload or ApprovalBody()
    try:
        run = reject_run(
            db,
            run_id=run_id,
            actor=actor_for(request),
            note=body.note,
            ip=client_ip(request),
        )
        return _run_payload(db, request, run)
    except RunbookError as exc:
        raise _http(exc) from exc


@router.post("/runbook-runs/{run_id}/execute")
def execute_run_endpoint(
    run_id: int,
    request: Request,
    payload: Optional[ExecuteBody] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """记录执行请求（approved -> execution_requested；需要 requester/admin，且复核冻结窗口）。"""
    require_role(request, ROLE_REQUESTER, ROLE_ADMIN)
    body = payload or ExecuteBody()
    try:
        run = execute_run(
            db,
            run_id=run_id,
            actor=actor_for(request),
            note=body.note,
            ip=client_ip(request),
        )
        return _run_payload(db, request, run)
    except RunbookError as exc:
        raise _http(exc) from exc
