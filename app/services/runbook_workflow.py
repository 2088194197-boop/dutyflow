"""Runbook 申请 / 四眼审批 / 执行请求工作流（M3）+ M4 执行状态。

状态机：
    planned ──request_approval──▶ pending_approval ──quorum 票通过──▶ approved ──execute_run──▶ execution_requested
                                     │  └─reject_run──▶ rejected                          │  (M4 执行器 claim + 锁 + CAS)
                                     └─超时──▶ expired          approved ──超时──▶ expired  ▼
                                                                        executing ──▶ verifying ──▶ succeeded
                                                                                        │              │
                                                                                        └──(失败)──▶ rollback ──▶ rolled_back
                                                                                                          └──▶ failed

M3 只负责记录「执行请求」；M4 的 app/executors 负责真实执行并回写 executing/verifying/succeeded/failed/rolled_back。

关键约束（均在服务层强制，API 与页面表单共用）：
- 四眼原则：申请人/计划创建人不能审批自己的计划（即使管理员也不行）；
- 同一审批人只能投一票；达到 APPROVAL_QUORUM（默认 2）才通过；
- 交易时段冻结：destructive 计划在冻结窗口内不允许提交审批，除非填写 break-glass 理由；
  执行时再次复核冻结窗口（若提交时未走 break-glass 而被冻结 → freeze_blocked）；
- 快照一致：审批/执行时重新加载 runbook 文件并比对 snapshot_sha256，
  文件被改动或删除 → runbook_changed，必须重新生成计划，避免「审批的是 A、执行的是 B」；
- 审批窗口 = 提交时刻 + APPROVAL_TTL_SECONDS；通过后执行窗口 = 通过时刻 + 同时长；
- 每一步都写审计链（runbook.* / approval.*）与事故时间线（runbook_* 事件）；M3 暂不发 MQ 通知。
"""
from __future__ import annotations

import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..audit import append_audit
from ..config import get_settings
from ..models import Alert, Incident, IncidentEvent, RunbookApproval, RunbookRun, RunbookRunStep
from ..runbooks import (
    ALLOWED_ACTIONS,
    ACTION_LABELS,
    Runbook,
    RunbookLoadError,
    evaluate_preconditions,
    get_runbooks,
    snapshot_sha256,
)
from ..timeutil import to_naive_utc, utcnow
from .change_window import evaluate_change_window

logger = logging.getLogger(__name__)

STATUS_PLANNED = "planned"
STATUS_PENDING_APPROVAL = "pending_approval"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"
STATUS_EXECUTION_REQUESTED = "execution_requested"
STATUS_EXECUTING = "executing"
STATUS_VERIFYING = "verifying"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_ROLLED_BACK = "rolled_back"

STATUS_LABELS = {
    STATUS_PLANNED: "已生成计划",
    STATUS_PENDING_APPROVAL: "待审批",
    STATUS_APPROVED: "已通过",
    STATUS_REJECTED: "已驳回",
    STATUS_EXPIRED: "已过期",
    STATUS_EXECUTION_REQUESTED: "已请求执行",
    STATUS_EXECUTING: "执行中",
    STATUS_VERIFYING: "验证中",
    STATUS_SUCCEEDED: "已完成",
    STATUS_FAILED: "执行失败",
    STATUS_ROLLED_BACK: "已回滚止损",
}
STATUS_TONES = {
    STATUS_PLANNED: "neutral",
    STATUS_PENDING_APPROVAL: "warn",
    STATUS_APPROVED: "ok",
    STATUS_REJECTED: "danger",
    STATUS_EXPIRED: "neutral",
    STATUS_EXECUTION_REQUESTED: "ok",
    STATUS_EXECUTING: "warn",
    STATUS_VERIFYING: "warn",
    STATUS_SUCCEEDED: "ok",
    STATUS_FAILED: "danger",
    STATUS_ROLLED_BACK: "warn",
}
#: 执行器正在处理（页面可轮询）与已终结的状态集合
EXECUTION_ACTIVE_STATUSES = (STATUS_EXECUTION_REQUESTED, STATUS_EXECUTING, STATUS_VERIFYING)
TERMINAL_STATUSES = (STATUS_SUCCEEDED, STATUS_FAILED, STATUS_ROLLED_BACK)
HISTORY_STATUSES = (
    STATUS_REJECTED,
    STATUS_EXPIRED,
    STATUS_EXECUTION_REQUESTED,
    STATUS_EXECUTING,
    STATUS_VERIFYING,
    STATUS_SUCCEEDED,
    STATUS_FAILED,
    STATUS_ROLLED_BACK,
)
STEP_STATUS_LABELS = {
    "pending": "待执行",
    "running": "执行中",
    "succeeded": "已完成",
    "failed": "失败",
    "skipped": "已跳过",
}
STEP_STATUS_TONES = {
    "pending": "neutral",
    "running": "warn",
    "succeeded": "ok",
    "failed": "danger",
    "skipped": "neutral",
}
PHASE_LABELS = {"step": "执行步骤", "verify": "验证步骤", "rollback": "回滚步骤"}
RISK_LABELS = {"low": "低风险", "medium": "中风险", "high": "高风险"}
RISK_TONES = {"low": "ok", "medium": "warn", "high": "danger"}
NOTE_MAX_LEN = 300
REASON_MAX_LEN = 300
QUORUM_MIN = 1
QUORUM_MAX = 3


class RunbookError(Exception):
    """工作流错误：code 用于 API 文案 / 页面 notice，http_status 用于 API 状态码。"""

    def __init__(self, code: str, message: str, http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status

    def detail(self) -> str:
        return f"{self.code}: {self.message}"


# --------------------------------------------------------------------------- helpers


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return to_naive_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp(now: Optional[datetime]) -> datetime:
    return to_naive_utc(now) if now is not None else utcnow()


def _clean_note(note: Optional[str]) -> Optional[str]:
    text = (note or "").strip()
    if not text:
        return None
    return text[:NOTE_MAX_LEN]


def _clean_reason(reason: Optional[str]) -> Optional[str]:
    text = " ".join((reason or "").split()).strip()
    if not text:
        return None
    return text[:REASON_MAX_LEN]


def _settings():
    return get_settings()


def _quorum() -> int:
    return max(QUORUM_MIN, min(QUORUM_MAX, int(_settings().approval_quorum)))


def _ttl_seconds() -> int:
    return int(_settings().approval_ttl_seconds)


def _get_incident(db: Session, incident_id: int) -> Incident:
    incident = db.get(Incident, incident_id)
    if incident is None:
        raise RunbookError("incident_not_found", "事故不存在。", 404)
    return incident


def _get_run(db: Session, run_id: int) -> RunbookRun:
    """读取并锁定处置计划行（SELECT ... FOR UPDATE）。

    所有会改状态的计划操作（提交审批 / 审批 / 驳回 / 请求执行）都经由本函数：
    MySQL/InnoDB 下对 runbook_runs 行加排他锁，使并发审批、并发执行请求串行化；
    SQLite 忽略 FOR UPDATE，由 app/db.py 的 BEGIN IMMEDIATE 在事务开始时串行化写事务。
    """
    run = (
        db.execute(select(RunbookRun).where(RunbookRun.id == run_id).with_for_update())
        .scalars()
        .first()
    )
    if run is None:
        raise RunbookError("runbook_run_not_found", "处置计划不存在。", 404)
    return run


def _alerts_for(db: Session, incident_id: int) -> List[Alert]:
    return list(
        db.execute(select(Alert).where(Alert.incident_id == incident_id).order_by(Alert.id.asc()))
        .scalars()
        .all()
    )


def _alert_facts(alerts: List[Alert]) -> Tuple[List[str], List[str]]:
    names: List[str] = []
    services: List[str] = []
    for alert in alerts:
        if alert.alertname and alert.alertname not in names:
            names.append(alert.alertname)
        labels = alert.labels_json or {}
        service = labels.get("service") if isinstance(labels, dict) else None
        if service and service not in services:
            services.append(str(service))
    return names, services


def evaluate_for_incident(
    db: Session, incident: Incident, runbook: Runbook
) -> List[Any]:
    alerts = _alerts_for(db, incident.id)
    alertnames, alert_services = _alert_facts(alerts)
    return evaluate_preconditions(
        runbook,
        service=incident.service or "",
        status=incident.status,
        alertnames=alertnames,
        alert_services=alert_services,
    )


def _current_runbook(run: RunbookRun) -> Runbook:
    """重新加载当前磁盘上的 Runbook；缺失时按 runbook_changed 处理。"""
    try:
        runbooks = get_runbooks()
    except RunbookLoadError as exc:
        raise RunbookError("runbook_unavailable", f"Runbook 文件当前不可用：{exc}", 409) from exc
    runbook = runbooks.get(run.runbook_name)
    if runbook is None:
        raise RunbookError("runbook_changed", "Runbook 文件已被移除，请重新生成处置计划。", 409)
    return runbook


def _require_current_snapshot(run: RunbookRun) -> Runbook:
    runbook = _current_runbook(run)
    current_sha = snapshot_sha256({k: v for k, v in runbook.to_dict().items() if k != "sha256"})
    if not hmac.compare_digest(current_sha, run.snapshot_sha256):
        raise RunbookError(
            "runbook_changed",
            "Runbook 文件在计划生成后发生了改动（快照 SHA-256 不一致），请重新生成计划并发起审批。",
            409,
        )
    return runbook


def _add_event(
    db: Session,
    *,
    incident_id: int,
    event_type: str,
    message: str,
    actor: str,
    payload: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> IncidentEvent:
    event = IncidentEvent(
        incident_id=incident_id,
        event_type=event_type,
        actor=(actor or "system")[:64],
        message=message[:500],
        payload_json=payload or {},
        created_at=_stamp(now),
    )
    db.add(event)
    return event


def _dry_run(step) -> Dict[str, Any]:
    params = step.params or {}
    action = step.action
    if action == "k8s.get_rollout":
        target = f"{params.get('namespace')}/{params.get('deployment')}"
        return {
            "summary": f"只读查询 deployment/{params.get('deployment')} 当前 revision 与副本状态（不修改集群）",
            "would_change": False,
            "target": target,
        }
    if action == "k8s.rollout_undo":
        target = f"{params.get('namespace')}/{params.get('deployment')}"
        return {
            "summary": (
                f"将 deployment/{params.get('deployment')} 回滚到 {params.get('to_revision')} revision"
                "（执行阶段才会真正调用集群）"
            ),
            "would_change": True,
            "target": target,
        }
    if action == "nginx.enable_maintenance":
        return {
            "summary": (
                f"为 Nginx 上游 {params.get('upstream')} 打开维护页，返回 503「{params.get('message')}」"
                "（执行阶段才会写入 Nginx）"
            ),
            "would_change": True,
            "target": str(params.get("upstream")),
        }
    if action == "nginx.disable_maintenance":
        return {
            "summary": f"关闭 Nginx 上游 {params.get('upstream')} 的维护页，恢复正常转发",
            "would_change": True,
            "target": str(params.get("upstream")),
        }
    if action == "http.check":
        return {
            "summary": f"GET {params.get('url')}，期望 HTTP {params.get('expect_status', 200)}",
            "would_change": False,
            "target": str(params.get("url")),
        }
    return {"summary": "未识别的动作（不应出现）", "would_change": False, "target": ""}


def _step_plan(step) -> Dict[str, Any]:
    return {
        "id": step.id,
        "title": step.title,
        "action": step.action,
        "action_label": ACTION_LABELS.get(step.action, step.action),
        "description": step.description,
        "params": dict(step.params),
        "dry_run": _dry_run(step),
    }


def build_plan(
    runbook: Runbook,
    *,
    actor: str,
    now: datetime,
    preconditions: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """生成 dry-run 计划（纯数据，不执行任何变更）。"""
    return {
        "generated_at": _iso(now),
        "generated_by": actor,
        "mode": "dry-run",
        "note": "dry-run 计划只描述将要执行的动作与影响范围；审批通过并请求执行后，由 M4 执行器按步骤真实执行并回写证据。",
        "risk": runbook.risk,
        "destructive": runbook.destructive,
        "steps": [_step_plan(step) for step in runbook.steps],
        "verification": [_step_plan(step) for step in runbook.verification],
        "rollback": [_step_plan(step) for step in runbook.rollback],
        "preconditions_checked": [item.to_dict() for item in (preconditions or [])],
    }


def _new_run_no(db: Session, now: datetime) -> str:
    for _ in range(8):
        candidate = f"RB-{now.strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
        exists = (
            db.execute(select(RunbookRun.id).where(RunbookRun.run_no == candidate))
            .scalars()
            .first()
        )
        if exists is None:
            return candidate
    raise RunbookError("run_no_generation_failed", "生成处置单号失败，请重试。", 500)


def _approvals_for(db: Session, run_id: int) -> List[RunbookApproval]:
    return list(
        db.execute(
            select(RunbookApproval)
            .where(RunbookApproval.run_id == run_id)
            .order_by(RunbookApproval.id.asc())
        )
        .scalars()
        .all()
    )


def _approved_count(approvals: List[RunbookApproval]) -> int:
    return sum(1 for item in approvals if item.decision == "approved")


# --------------------------------------------------------------------------- expiry


def _expire_run(db: Session, run: RunbookRun, now: datetime) -> bool:
    """把已超时的 pending_approval / approved 置为 expired；返回是否发生状态变化（不 commit）。"""
    phase: Optional[str] = None
    deadline: Optional[datetime] = None
    if run.status == STATUS_PENDING_APPROVAL:
        phase, deadline = "approval", run.approval_expires_at
    elif run.status in (STATUS_APPROVED, STATUS_EXECUTION_REQUESTED):
        phase, deadline = "execution", run.execution_expires_at
    if phase is None or deadline is None or now < deadline:
        return False
    run.status = STATUS_EXPIRED
    run.expired_at = now
    run.updated_at = now
    append_audit(
        db,
        action="runbook.expired",
        actor="system:workflow",
        incident_id=run.incident_id,
        payload={
            "run_no": run.run_no,
            "runbook_name": run.runbook_name,
            "phase": phase,
            "deadline": _iso(deadline),
            "expired_at": _iso(now),
        },
    )
    _add_event(
        db,
        incident_id=run.incident_id,
        event_type="runbook_expired",
        actor="system:workflow",
        message=(
            f"处置计划 {run.run_no} 的{'审批' if phase == 'approval' else '执行'}窗口已过期，需重新发起。"
        ),
        payload={"run_no": run.run_no, "runbook_name": run.runbook_name, "phase": phase},
        now=now,
    )
    return True


def expire_stale_runs(db: Session, *, now: Optional[datetime] = None) -> int:
    """惰性清理：把所有已超时的待审批/已通过计划标记为过期并写审计。"""
    stamp = _stamp(now)
    runs = list(
        db.execute(
            select(RunbookRun).where(
                RunbookRun.status.in_(
                    [STATUS_PENDING_APPROVAL, STATUS_APPROVED, STATUS_EXECUTION_REQUESTED]
                )
            )
        )
        .scalars()
        .all()
    )
    changed = 0
    for run in runs:
        if _expire_run(db, run, stamp):
            changed += 1
    if changed:
        db.commit()
    return changed


# --------------------------------------------------------------------------- transitions


def plan_run(
    db: Session,
    *,
    incident_id: int,
    runbook_name: str,
    actor: str,
    ip: Optional[str] = None,
    now: Optional[datetime] = None,
) -> RunbookRun:
    """为事故生成一条 dry-run 处置计划（planned）。"""
    stamp = _stamp(now)
    try:
        runbooks = get_runbooks()
    except RunbookLoadError as exc:
        raise RunbookError("runbook_unavailable", f"Runbook 文件当前不可用：{exc}", 409) from exc
    runbook = runbooks.get(runbook_name)
    if runbook is None:
        raise RunbookError("runbook_not_found", f"未找到 Runbook：{runbook_name}", 404)
    incident = _get_incident(db, incident_id)
    preconditions = evaluate_for_incident(db, incident, runbook)
    failed = [item for item in preconditions if not item.passed]
    if failed:
        detail = "；".join(f"{item.description}（{item.detail}）" for item in failed)
        raise RunbookError("precondition_failed", f"前置条件未满足：{detail}", 409)

    snapshot = runbook.to_dict()
    sha = snapshot.pop("sha256")
    plan = build_plan(runbook, actor=actor, now=stamp, preconditions=preconditions)
    run_no = _new_run_no(db, stamp)
    run = RunbookRun(
        run_no=run_no,
        incident_id=incident.id,
        incident_no=incident.incident_no,
        runbook_name=runbook.name,
        runbook_title=runbook.title,
        runbook_version=runbook.version,
        risk=runbook.risk,
        destructive=bool(runbook.destructive),
        break_glass=False,
        break_glass_reason=None,
        status=STATUS_PLANNED,
        snapshot_json=snapshot,
        snapshot_sha256=sha,
        plan_json=plan,
        created_by=actor[:64],
        created_at=stamp,
        updated_at=stamp,
    )
    db.add(run)
    db.flush()
    append_audit(
        db,
        action="runbook.planned",
        actor=actor[:64],
        incident_id=incident.id,
        payload={
            "run_no": run.run_no,
            "runbook_name": runbook.name,
            "runbook_title": runbook.title,
            "runbook_version": runbook.version,
            "risk": runbook.risk,
            "destructive": bool(runbook.destructive),
            "break_glass": False,
            "snapshot_sha256": sha,
            "incident_no": incident.incident_no,
            "ip": ip,
        },
    )
    _add_event(
        db,
        incident_id=incident.id,
        event_type="runbook_planned",
        actor=actor[:64],
        message=f"已生成处置计划 {run.run_no}：{runbook.title}（dry-run，未执行）",
        payload={
            "run_no": run.run_no,
            "runbook_name": runbook.name,
            "risk": runbook.risk,
            "destructive": bool(runbook.destructive),
        },
        now=stamp,
    )
    db.commit()
    return run


def request_approval(
    db: Session,
    *,
    run_id: int,
    actor: str,
    note: Optional[str] = None,
    break_glass_reason: Optional[str] = None,
    ip: Optional[str] = None,
    now: Optional[datetime] = None,
) -> RunbookRun:
    """把 planned 计划提交四眼审批；冻结窗口内 destructive 需 break-glass 理由。"""
    stamp = _stamp(now)
    run = _get_run(db, run_id)
    if run.status == STATUS_PENDING_APPROVAL:
        raise RunbookError("already_requested", "该处置计划已提交审批，请勿重复提交。", 409)
    if run.status != STATUS_PLANNED:
        raise RunbookError(
            "invalid_state",
            f"当前状态为「{STATUS_LABELS.get(run.status, run.status)}」，只有「已生成计划」可以提交审批。",
            409,
        )
    _require_current_snapshot(run)

    settings = _settings()
    ttl = _ttl_seconds()
    clean_reason = _clean_reason(break_glass_reason)
    clean_note = _clean_note(note)
    freeze_state: Optional[str] = None
    freeze_code: Optional[str] = None
    break_glass = False
    if run.destructive:
        window = evaluate_change_window(db, now=stamp)
        freeze_state = window.label
        freeze_code = window.reason_code
        if window.frozen:
            if not clean_reason:
                raise RunbookError(
                    "break_glass_reason_required",
                    f"当前处于冻结窗口（{window.label}），高风险处置默认禁止；如确需执行，请填写 break-glass 理由。",
                    409,
                )
            break_glass = True

    run.status = STATUS_PENDING_APPROVAL
    run.requested_by = actor[:64]
    run.requested_at = stamp
    run.approval_expires_at = stamp + timedelta(seconds=ttl)
    run.break_glass = break_glass
    run.break_glass_reason = clean_reason if break_glass else None
    run.approved_at = None
    run.execution_expires_at = None
    run.expired_at = None
    run.updated_at = stamp
    append_audit(
        db,
        action="approval.requested",
        actor=actor[:64],
        incident_id=run.incident_id,
        payload={
            "run_no": run.run_no,
            "runbook_name": run.runbook_name,
            "runbook_title": run.runbook_title,
            "risk": run.risk,
            "destructive": bool(run.destructive),
            "break_glass": break_glass,
            "break_glass_reason": run.break_glass_reason,
            "freeze_state": freeze_state,
            "freeze_reason_code": freeze_code,
            "approval_ttl_seconds": ttl,
            "approval_expires_at": _iso(run.approval_expires_at),
            "quorum": _quorum(),
            "note": clean_note,
            "ip": ip,
        },
    )
    message = (
        f"已提交四眼审批 {run.run_no}：{run.runbook_title}（需 {_quorum()} 人通过，"
        f"{ttl // 60} 分钟内有效）"
    )
    if break_glass:
        message = f"{message}；break-glass：{run.break_glass_reason}"
    _add_event(
        db,
        incident_id=run.incident_id,
        event_type="runbook_approval_requested",
        actor=actor[:64],
        message=message,
        payload={
            "run_no": run.run_no,
            "runbook_name": run.runbook_name,
            "break_glass": break_glass,
            "break_glass_reason": run.break_glass_reason,
            "approval_expires_at": _iso(run.approval_expires_at),
            "quorum": _quorum(),
        },
        now=stamp,
    )
    db.commit()
    return run


def approve_run(
    db: Session,
    *,
    run_id: int,
    actor: str,
    note: Optional[str] = None,
    ip: Optional[str] = None,
    now: Optional[datetime] = None,
) -> RunbookRun:
    """审批通过一票；达到 quorum 后转为 approved 并开始执行窗口计时。"""
    stamp = _stamp(now)
    run = _get_run(db, run_id)
    if run.status in (STATUS_PENDING_APPROVAL, STATUS_APPROVED) and _expire_run(db, run, stamp):
        db.commit()
        raise RunbookError(
            "approval_expired",
            "审批窗口已过期，本次审批未生效；请重新生成计划并发起审批。",
            409,
        )
    if run.status != STATUS_PENDING_APPROVAL:
        raise RunbookError(
            "not_pending_approval",
            f"当前状态为「{STATUS_LABELS.get(run.status, run.status)}」，该计划不在待审批状态。",
            409,
        )
    if actor in (run.requested_by, run.created_by):
        raise RunbookError(
            "self_approval_forbidden",
            "四眼原则：申请人/计划创建人不能审批自己的处置计划。",
            403,
        )
    _require_current_snapshot(run)
    existing = (
        db.execute(
            select(RunbookApproval).where(
                RunbookApproval.run_id == run.id,
                RunbookApproval.approver == actor[:64],
            )
        )
        .scalars()
        .first()
    )
    if existing is not None:
        raise RunbookError("duplicate_approval", "你已对该处置计划投过票，不能重复审批。", 409)

    clean_note = _clean_note(note)
    quorum = _quorum()
    ttl = _ttl_seconds()
    approval = RunbookApproval(
        run_id=run.id,
        approver=actor[:64],
        decision="approved",
        note=clean_note,
        created_at=stamp,
    )
    db.add(approval)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise RunbookError("duplicate_approval", "你已对该处置计划投过票，不能重复审批。", 409) from exc
    approvals = _approvals_for(db, run.id)
    count = _approved_count(approvals)
    reached = count >= quorum
    run.updated_at = stamp
    if reached:
        run.status = STATUS_APPROVED
        run.approved_at = stamp
        run.execution_expires_at = stamp + timedelta(seconds=ttl)
    append_audit(
        db,
        action="approval.approved",
        actor=actor[:64],
        incident_id=run.incident_id,
        payload={
            "run_no": run.run_no,
            "runbook_name": run.runbook_name,
            "approver": actor[:64],
            "note": clean_note,
            "approvals": count,
            "quorum": quorum,
            "quorum_reached": reached,
            "approval_expires_at": _iso(run.approval_expires_at),
            "execution_expires_at": _iso(run.execution_expires_at),
            "ip": ip,
        },
    )
    if reached:
        _add_event(
            db,
            incident_id=run.incident_id,
            event_type="runbook_approved",
            actor=actor[:64],
            message=(
                f"四眼审批通过（{count}/{quorum}）：{run.run_no} 已获准执行「{run.runbook_title}」，"
                f"执行窗口 {ttl // 60} 分钟。"
            ),
            payload={
                "run_no": run.run_no,
                "approvals": count,
                "quorum": quorum,
                "execution_expires_at": _iso(run.execution_expires_at),
            },
            now=stamp,
        )
    else:
        _add_event(
            db,
            incident_id=run.incident_id,
            event_type="runbook_approval_recorded",
            actor=actor[:64],
            message=f"审批通过（{count}/{quorum}）：{actor} 已通过 {run.run_no}，等待其余审批人。",
            payload={"run_no": run.run_no, "approvals": count, "quorum": quorum},
            now=stamp,
        )
    db.commit()
    return run


def reject_run(
    db: Session,
    *,
    run_id: int,
    actor: str,
    note: Optional[str] = None,
    ip: Optional[str] = None,
    now: Optional[datetime] = None,
) -> RunbookRun:
    """驳回待审批计划；驳回原因写入审计与时间线。"""
    stamp = _stamp(now)
    run = _get_run(db, run_id)
    if run.status in (STATUS_PENDING_APPROVAL, STATUS_APPROVED) and _expire_run(db, run, stamp):
        db.commit()
        raise RunbookError(
            "approval_expired",
            "审批窗口已过期，本次驳回未生效；请重新生成计划并发起审批。",
            409,
        )
    if run.status != STATUS_PENDING_APPROVAL:
        raise RunbookError(
            "not_pending_approval",
            f"当前状态为「{STATUS_LABELS.get(run.status, run.status)}」，该计划不在待审批状态。",
            409,
        )
    if actor in (run.requested_by, run.created_by):
        raise RunbookError(
            "self_approval_forbidden",
            "四眼原则：申请人/计划创建人不能审批（含驳回）自己的处置计划。",
            403,
        )
    existing = (
        db.execute(
            select(RunbookApproval).where(
                RunbookApproval.run_id == run.id,
                RunbookApproval.approver == actor[:64],
            )
        )
        .scalars()
        .first()
    )
    if existing is not None:
        raise RunbookError("duplicate_approval", "你已对该处置计划投过票，不能重复审批。", 409)

    clean_note = _clean_note(note)
    ticket = RunbookApproval(
        run_id=run.id,
        approver=actor[:64],
        decision="rejected",
        note=clean_note,
        created_at=stamp,
    )
    db.add(ticket)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise RunbookError("duplicate_approval", "你已对该处置计划投过票，不能重复审批。", 409) from exc
    run.status = STATUS_REJECTED
    run.rejected_by = actor[:64]
    run.rejected_at = stamp
    run.reject_reason = clean_note
    run.updated_at = stamp
    append_audit(
        db,
        action="approval.rejected",
        actor=actor[:64],
        incident_id=run.incident_id,
        payload={
            "run_no": run.run_no,
            "runbook_name": run.runbook_name,
            "rejected_by": actor[:64],
            "reject_reason": clean_note,
            "ip": ip,
        },
    )
    _add_event(
        db,
        incident_id=run.incident_id,
        event_type="runbook_rejected",
        actor=actor[:64],
        message=(
            f"审批驳回：{actor} 驳回 {run.run_no}（{run.runbook_title}）：{clean_note or '未填写原因'}"
        ),
        payload={
            "run_no": run.run_no,
            "runbook_name": run.runbook_name,
            "reject_reason": clean_note,
        },
        now=stamp,
    )
    db.commit()
    return run


def execute_run(
    db: Session,
    *,
    run_id: int,
    actor: str,
    note: Optional[str] = None,
    ip: Optional[str] = None,
    now: Optional[datetime] = None,
) -> RunbookRun:
    """记录执行请求（execution_requested）；由 M4 执行器 worker 领取后真实执行。"""
    stamp = _stamp(now)
    run = _get_run(db, run_id)
    if run.status in (STATUS_PENDING_APPROVAL, STATUS_APPROVED) and _expire_run(db, run, stamp):
        db.commit()
        raise RunbookError(
            "approval_expired",
            "审批或执行窗口已过期，不能请求执行；请重新生成计划并发起审批。",
            409,
        )
    if run.status != STATUS_APPROVED:
        raise RunbookError(
            "approval_required",
            f"当前状态为「{STATUS_LABELS.get(run.status, run.status)}」，必须先完成四眼审批后才能请求执行。",
            409,
        )
    _require_current_snapshot(run)
    freeze_state: Optional[str] = None
    freeze_code: Optional[str] = None
    if run.destructive:
        window = evaluate_change_window(db, now=stamp)
        freeze_state = window.label
        freeze_code = window.reason_code
        if window.frozen and not run.break_glass:
            raise RunbookError(
                "freeze_blocked",
                f"当前处于冻结窗口（{window.label}）：本计划提交审批时未走 break-glass，执行被拒绝；"
                "请在非交易时段重新发起，或由申请人填写 break-glass 理由后重新走审批。",
                409,
            )
    clean_note = _clean_note(note)
    approvals = _approvals_for(db, run.id)
    count = _approved_count(approvals)
    run.status = STATUS_EXECUTION_REQUESTED
    run.execution_requested_by = actor[:64]
    run.execution_requested_at = stamp
    run.execution_note = clean_note
    run.updated_at = stamp
    append_audit(
        db,
        action="runbook.execution_requested",
        actor=actor[:64],
        incident_id=run.incident_id,
        payload={
            "run_no": run.run_no,
            "runbook_name": run.runbook_name,
            "runbook_title": run.runbook_title,
            "risk": run.risk,
            "destructive": bool(run.destructive),
            "break_glass": bool(run.break_glass),
            "break_glass_reason": run.break_glass_reason,
            "execution_note": clean_note,
            "approvals": count,
            "quorum": _quorum(),
            "approved_at": _iso(run.approved_at),
            "execution_expires_at": _iso(run.execution_expires_at),
            "freeze_state": freeze_state,
            "freeze_reason_code": freeze_code,
            "executor": "k8s-executor",
            "ip": ip,
        },
    )
    _add_event(
        db,
        incident_id=run.incident_id,
        event_type="runbook_execution_requested",
        actor=actor[:64],
        message=(
            f"执行请求已记录 {run.run_no}：{actor} 请求执行「{run.runbook_title}」；"
            "等待执行器消费执行请求，并按步骤回写执行与验证结果。"
        ),
        payload={
            "run_no": run.run_no,
            "runbook_name": run.runbook_name,
            "execution_note": clean_note,
            "break_glass": bool(run.break_glass),
        },
        now=stamp,
    )
    db.commit()
    return run


# --------------------------------------------------------------------------- serialization


def run_to_dict(
    db: Session,
    run: RunbookRun,
    *,
    include_snapshot: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """API/页面共用序列化；不惰性过期（调用方先 expire_stale_runs）。"""
    stamp = _stamp(now)
    approvals = _approvals_for(db, run.id)
    quorum = _quorum()
    approved = _approved_count(approvals)
    incident = db.get(Incident, run.incident_id)
    expires_at: Optional[datetime] = None
    if run.status == STATUS_PENDING_APPROVAL:
        expires_at = run.approval_expires_at
    elif run.status == STATUS_APPROVED:
        expires_at = run.execution_expires_at
    is_expired = bool(
        expires_at is not None
        and run.status in (STATUS_PENDING_APPROVAL, STATUS_APPROVED)
        and stamp >= expires_at
    )
    data: Dict[str, Any] = {
        "id": run.id,
        "run_no": run.run_no,
        "incident_id": run.incident_id,
        "incident_no": run.incident_no,
        "incident_title": incident.title if incident is not None else None,
        "runbook_name": run.runbook_name,
        "runbook_title": run.runbook_title,
        "runbook_version": run.runbook_version,
        "risk": run.risk,
        "risk_label": RISK_LABELS.get(run.risk, run.risk),
        "destructive": bool(run.destructive),
        "break_glass": bool(run.break_glass),
        "break_glass_reason": run.break_glass_reason,
        "status": run.status,
        "status_label": STATUS_LABELS.get(run.status, run.status),
        "status_tone": STATUS_TONES.get(run.status, "neutral"),
        "snapshot_sha256": run.snapshot_sha256,
        "plan": run.plan_json,
        "created_by": run.created_by,
        "created_at": _iso(run.created_at),
        "requested_by": run.requested_by,
        "requested_at": _iso(run.requested_at),
        "approval_expires_at": _iso(run.approval_expires_at),
        "approved_at": _iso(run.approved_at),
        "execution_expires_at": _iso(run.execution_expires_at),
        "rejected_by": run.rejected_by,
        "rejected_at": _iso(run.rejected_at),
        "reject_reason": run.reject_reason,
        "execution_requested_by": run.execution_requested_by,
        "execution_requested_at": _iso(run.execution_requested_at),
        "execution_note": run.execution_note,
        "expired_at": _iso(run.expired_at),
        "updated_at": _iso(run.updated_at),
        "execution_started_at": _iso(run.execution_started_at),
        "execution_finished_at": _iso(run.execution_finished_at),
        "execution_attempts": int(run.execution_attempts or 0),
        "executed_by": run.executed_by,
        "execution_error": run.execution_error,
        "verification_passed": run.verification_passed,
        "rolled_back_at": _iso(run.rolled_back_at),
        "rollback_reason": run.rollback_reason,
        "is_terminal": run.status in TERMINAL_STATUSES,
        "execution_active": run.status in EXECUTION_ACTIVE_STATUSES,
        "quorum": quorum,
        "approved_count": approved,
        "pending_approvals": max(quorum - approved, 0),
        "expires_at": _iso(expires_at),
        "is_expired": is_expired,
        "approvals": [
            {
                "id": item.id,
                "approver": item.approver,
                "decision": item.decision,
                "decision_label": "通过" if item.decision == "approved" else "驳回",
                "note": item.note,
                "created_at": _iso(item.created_at),
            }
            for item in approvals
        ],
    }
    step_rows = (
        db.execute(
            select(RunbookRunStep)
            .where(RunbookRunStep.run_id == run.id)
            .order_by(RunbookRunStep.seq.asc())
        )
        .scalars()
        .all()
    )
    data["steps"] = [
        {
            "id": item.id,
            "seq": item.seq,
            "phase": item.phase,
            "phase_label": PHASE_LABELS.get(item.phase, item.phase),
            "step_id": item.step_id,
            "title": item.title,
            "action": item.action,
            "action_label": ACTION_LABELS.get(item.action, item.action),
            "status": item.status,
            "status_label": STEP_STATUS_LABELS.get(item.status, item.status),
            "status_tone": STEP_STATUS_TONES.get(item.status, "neutral"),
            "target": item.target,
            "params": item.params_json or {},
            "result": item.result_json,
            "duration_ms": item.duration_ms,
            "started_at": _iso(item.started_at),
            "finished_at": _iso(item.finished_at),
            "error": item.error,
        }
        for item in step_rows
    ]
    data["step_counts"] = {
        status: sum(1 for item in step_rows if item.status == status)
        for status in ("pending", "running", "succeeded", "failed", "skipped")
    }
    if include_snapshot:
        data["snapshot"] = run.snapshot_json
    return data
