"""M5 事故回放：把事件、审批、执行、治理与审计记录重排成一条可播放的时间线。

回放是「记录重放」，不是重新执行：这里只读库，不触发任何 K8s / Nginx / HTTP 动作。
每条时间线同时携带 UTC 与北京时间（CST，UTC+8）文本，并保留原始事件/审计行以便追溯。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..audit import verify_audit_chain
from ..models import (
    Alert,
    AuditLog,
    EvidenceExport,
    Incident,
    IncidentEvent,
    RunbookRun,
)
from ..timeutil import format_cst, format_utc, to_naive_utc, utcnow
from .postmortem import get_postmortem, missing_fields, missing_labels, postmortem_to_dict
from .runbook_workflow import run_to_dict

DISCLAIMER = (
    "回放是记录重放，不是重新执行：以下时间线由已落库的事件、审批、执行与审计记录按时间重排，"
    "不会触发任何 K8s / Nginx / HTTP 动作。"
)

LAYER_ORDER: Dict[str, int] = {"event": 0, "approval": 1, "execution": 2, "governance": 3, "audit": 4}
LAYER_LABELS: Dict[str, str] = {
    "event": "事件",
    "approval": "审批",
    "execution": "执行",
    "governance": "治理",
    "audit": "审计",
}
NARRATIVE_LAYERS: Tuple[str, ...] = ("event", "approval", "execution", "governance")
GOVERNANCE_BOUND_ACTIONS: Tuple[str, ...] = ("postmortem.updated", "evidence.exported")
WINDOW_ACTIONS: Tuple[str, ...] = ("config.change_window_override", "config.change_window_clear")

SEVERITY_META: Dict[str, Tuple[str, str]] = {
    "critical": ("严重", "danger"),
    "warning": ("警告", "warn"),
    "info": ("提示", "neutral"),
}
STATUS_META: Dict[str, Tuple[str, str]] = {
    "open": ("待处置", "warn"),
    "acknowledged": ("处理中", "info"),
    "resolved": ("已恢复", "ok"),
}
LIFECYCLE_LABELS: Dict[str, str] = {"open": "持续中", "acknowledged": "处理中", "resolved": "已恢复"}

# 与 app/main.py 的展示标签保持一致（回放/复盘独立于页面层，避免循环导入）。
EVENT_TYPE_LABELS: Dict[str, str] = {
    "incident_created": "事故建档",
    "alert_received": "收到告警",
    "incident_acknowledged": "确认接手",
    "incident_resolved": "事故恢复",
    "alert_resolved": "告警恢复",
    "runbook_planned": "生成处置计划",
    "runbook_approval_requested": "提交四眼审批",
    "runbook_approval_recorded": "审批通过",
    "runbook_approved": "四眼审批通过",
    "runbook_rejected": "审批驳回",
    "runbook_execution_requested": "请求执行",
    "runbook_execution_started": "开始执行",
    "runbook_execution_succeeded": "执行完成",
    "runbook_execution_failed": "执行失败",
    "runbook_rollback_started": "开始回滚止损",
    "runbook_rollback_succeeded": "回滚止损完成",
    "runbook_rollback_failed": "回滚止损失败",
    "runbook_execution_rolled_back": "已回滚止损",
    "runbook_expired": "计划过期",
}
AUDIT_ACTION_LABELS: Dict[str, str] = {
    "auth.login": "登录控制台",
    "auth.logout": "退出控制台",
    "incident.created": "事故建档",
    "incident.acknowledged": "确认接手",
    "incident.resolved": "标记恢复",
    "alert.resolved": "告警恢复",
    "runbook.planned": "生成处置计划",
    "approval.requested": "提交审批",
    "approval.approved": "审批通过",
    "approval.rejected": "审批驳回",
    "runbook.execution_requested": "请求执行",
    "runbook.execution_started": "执行器开始执行",
    "runbook.execution_succeeded": "执行完成并通过验证",
    "runbook.execution_failed": "执行失败",
    "runbook.rollback_started": "开始回滚止损",
    "runbook.execution_rolled_back": "已自动回滚止损",
    "runbook.expired": "计划过期",
    "config.change_window_override": "设置冻结覆盖",
    "config.change_window_clear": "清除冻结覆盖",
    "postmortem.updated": "更新复盘",
    "evidence.exported": "导出证据包",
}
EVENT_TONES: Dict[str, str] = {
    "incident_created": "warn",
    "alert_received": "neutral",
    "alert_resolved": "ok",
    "incident_acknowledged": "info",
    "incident_resolved": "ok",
}
STEP_STATUS_TONES: Dict[str, str] = {
    "succeeded": "ok",
    "failed": "danger",
    "skipped": "neutral",
    "running": "info",
    "pending": "neutral",
}


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return to_naive_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


def _short(value: Any, size: int = 12) -> str:
    text = str(value or "")
    if not text:
        return "—"
    return text[:size] + "…" if len(text) > size else text


def format_duration(start: Optional[datetime], end: Optional[datetime]) -> str:
    """与页面一致的时长文案：X 秒 / X 分钟 / X 小时 Y 分钟 / X 天 Y 小时。"""
    if start is None:
        return "—"
    finish = to_naive_utc(end) or utcnow()
    seconds = max(0, int((finish - to_naive_utc(start)).total_seconds()))
    if seconds < 60:
        return str(seconds) + " 秒"
    minutes, _ = divmod(seconds, 60)
    if minutes < 60:
        return str(minutes) + " 分钟"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return (str(hours) + " 小时 " + str(minutes) + " 分钟") if minutes else (str(hours) + " 小时")
    days, hours = divmod(hours, 24)
    return (str(days) + " 天 " + str(hours) + " 小时") if hours else (str(days) + " 天")


def actor_label(actor: Any) -> str:
    """把操作者标识转成可读文案：user:x → 用户 x；system:x → 系统 · x；executor:x → 执行器 · x。"""
    text = str(actor or "").strip()
    if not text:
        return "系统"
    for prefix, label in (("user:", "用户"), ("system:", "系统"), ("executor:", "执行器")):
        if text.startswith(prefix):
            rest = text[len(prefix):] or "—"
            return label + " · " + rest
    return text


def _audit_summary(row: AuditLog) -> str:
    """审计行的简短人话摘要；只复述 payload 里已有的事实。"""
    payload = row.payload_json if isinstance(row.payload_json, dict) else {}
    action = row.action or ""
    if action == "config.change_window_override":
        effective = payload.get("effective_date") or "—"
        mode = payload.get("mode_label") or payload.get("mode") or "—"
        note = payload.get("note") or "未填写"
        return "生效日期 " + str(effective) + "，覆盖模式 " + str(mode) + "；原因：" + str(note)
    if action == "config.change_window_clear":
        return "清除生效日期 " + str(payload.get("effective_date") or "—") + " 的人工覆盖，恢复按交易时段自动判定。"
    if action == "postmortem.updated":
        labels = payload.get("updated_labels") or payload.get("updated_fields") or []
        if isinstance(labels, list):
            labels = "、".join(str(item) for item in labels)
        text = "更新字段：" + (str(labels) if labels else "保存复盘字段")
        missing = payload.get("missing_labels") or []
        if isinstance(missing, list) and missing:
            text += "；仍待补充：" + "、".join(str(item) for item in missing)
        return text
    if action == "evidence.exported":
        valid = "有效" if payload.get("audit_valid_at_export") else "无效"
        return (
            str(payload.get("export_no") or "—")
            + " · "
            + str(payload.get("format") or "json")
            + " · "
            + str(payload.get("file_count") or 0)
            + " 个文件；导出时审计链"
            + valid
            + "。"
        )
    parts: List[str] = []
    for key, label in (
        ("run_no", "计划"),
        ("runbook_name", "预案"),
        ("incident_no", "事故"),
        ("reason", "原因"),
        ("note", "说明"),
        ("reject_reason", "驳回原因"),
        ("effective_date", "生效日期"),
        ("mode_label", "覆盖模式"),
    ):
        value = payload.get(key)
        if isinstance(value, list):
            value = "、".join(str(item) for item in value)
        if value not in (None, ""):
            parts.append(label + " " + str(value))
    return "；".join(parts)


def _step_facts(step: Dict[str, Any]) -> List[str]:
    """把每一步的执行结果压成「标签：值」事实列表（只取结果里真实存在的字段）。"""
    result = step.get("result") if isinstance(step.get("result"), dict) else {}
    facts: List[str] = []

    def add(label: str, key: str, suffix: str = "") -> None:
        value = result.get(key)
        if value is None or value == "" or isinstance(value, bool):
            return
        facts.append(label + "：" + str(value) + suffix)

    add("命名空间", "namespace")
    add("Deployment", "deployment")
    add("镜像", "image")
    add("回滚前 Revision", "from_revision")
    add("目标 Revision", "to_revision")
    add("回滚后 Revision", "new_revision")
    add("当前 Revision", "revision")
    add("入口模式", "mode")
    add("上游服务", "upstream")
    add("ConfigMap", "configmap")
    add("期望状态码", "expected_status")
    add("维护页文案", "message")
    add("期望副本", "replicas")
    add("就绪副本", "ready_replicas")
    add("应用版本", "app_version")
    if result.get("ready") is True:
        facts.append("就绪状态：是")
    elif result.get("ready") is False:
        facts.append("就绪状态：否")
    status = result.get("status")
    expect = result.get("expect_status")
    if status is not None:
        text = "HTTP 状态：" + str(status)
        if expect is not None:
            text += "（期望 " + str(expect) + "）"
        facts.append(text)
    duration = result.get("duration_ms")
    max_ms = result.get("max_duration_ms")
    if duration is not None:
        text = "响应耗时：" + str(duration) + " ms"
        if max_ms is not None:
            text += "（阈值 " + str(max_ms) + " ms）"
        facts.append(text)
    attempts = result.get("attempts")
    if attempts is not None and attempts != 1:
        facts.append("尝试次数：" + str(attempts))
    error = result.get("error")
    if error:
        facts.append("错误：" + str(error))
    return facts


def _step_samples(step: Dict[str, Any]) -> List[Dict[str, Any]]:
    result = step.get("result") if isinstance(step.get("result"), dict) else {}
    raw = result.get("samples")
    if not isinstance(raw, list):
        return []
    out: List[Dict[str, Any]] = []
    for sample in raw[:5]:
        if not isinstance(sample, dict):
            continue
        attempt = sample.get("attempt")
        status = sample.get("status")
        duration_ms = sample.get("duration_ms")
        ok = bool(sample.get("ok"))
        error = sample.get("error") or ""
        parts: List[str] = ["#" + str(attempt) if attempt is not None else "#?"]
        if status is not None:
            parts.append("HTTP " + str(status))
        if duration_ms is not None:
            parts.append(str(duration_ms) + " ms")
        parts.append("通过" if ok else "失败")
        if error:
            parts.append(str(error))
        out.append(
            {
                "attempt": attempt,
                "status": status,
                "duration_ms": duration_ms,
                "ok": ok,
                "error": str(error),
                "text": " · ".join(parts),
            }
        )
    return out


def _governance_detail(row: AuditLog) -> Tuple[str, str, List[str]]:
    """治理层条目：返回 (title, detail, facts)。只复述审计 payload。"""
    payload = row.payload_json if isinstance(row.payload_json, dict) else {}
    action = row.action or ""
    if action == "config.change_window_override":
        effective = payload.get("effective_date") or "—"
        mode = payload.get("mode_label") or payload.get("mode") or "—"
        note = payload.get("note") or "未填写"
        return (
            "设置人工冻结覆盖",
            "生效日期 " + str(effective) + "，覆盖模式 " + str(mode) + "；原因：" + str(note),
            ["生效日期：" + str(effective), "覆盖模式：" + str(mode)],
        )
    if action == "config.change_window_clear":
        effective = payload.get("effective_date") or "—"
        return (
            "清除人工冻结覆盖",
            "清除生效日期 " + str(effective) + " 的人工覆盖，恢复按交易时段自动判定。",
            ["生效日期：" + str(effective)],
        )
    if action == "postmortem.updated":
        labels = payload.get("updated_labels") or payload.get("updated_fields") or []
        if isinstance(labels, list):
            labels_text = "、".join(str(item) for item in labels)
        else:
            labels_text = str(labels)
        detail = "更新复盘字段：" + (labels_text or "保存复盘")
        missing = payload.get("missing_labels") or []
        if isinstance(missing, list) and missing:
            detail += "；仍待补充：" + "、".join(str(item) for item in missing)
        return ("更新复盘", detail, ["复盘负责人：" + str(payload.get("owner") or "待补充")])
    if action == "evidence.exported":
        valid = bool(payload.get("audit_valid_at_export"))
        detail = (
            str(payload.get("export_no") or "—")
            + " · "
            + str(payload.get("format") or "json")
            + " · "
            + str(payload.get("file_count") or 0)
            + " 个文件；导出时审计链"
            + ("有效" if valid else "无效")
            + "。"
        )
        facts = ["证据包 SHA-256：" + _short(payload.get("bundle_sha256"), 16), "清单 SHA-256：" + _short(payload.get("manifest_sha256"), 16)]
        return ("导出证据包", detail, facts)
    return (AUDIT_ACTION_LABELS.get(action, action or "治理操作"), _audit_summary(row), [])


def build_replay(
    db: Session,
    incident: Incident,
    *,
    now: Optional[datetime] = None,
    include_snapshot: bool = True,
) -> Dict[str, Any]:
    """聚合一次事故的回放数据（只读）。调用方负责先做懒过期（expire_stale_runs）。"""
    stamp = to_naive_utc(now) or utcnow()
    alerts = list(
        db.execute(
            select(Alert).where(Alert.incident_id == incident.id).order_by(Alert.received_at.asc(), Alert.id.asc())
        )
        .scalars()
        .all()
    )
    events = list(
        db.execute(
            select(IncidentEvent)
            .where(IncidentEvent.incident_id == incident.id)
            .order_by(IncidentEvent.created_at.asc(), IncidentEvent.id.asc())
        )
        .scalars()
        .all()
    )
    run_models = list(
        db.execute(
            select(RunbookRun)
            .where(RunbookRun.incident_id == incident.id)
            .order_by(RunbookRun.created_at.asc(), RunbookRun.id.asc())
        )
        .scalars()
        .all()
    )
    runs = [run_to_dict(db, run, include_snapshot=include_snapshot, now=stamp) for run in run_models]
    audit_rows = list(
        db.execute(
            select(AuditLog)
            .where(AuditLog.incident_id == incident.id)
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        )
        .scalars()
        .all()
    )
    window_end = to_naive_utc(incident.resolved_at) or stamp
    window_rows = list(
        db.execute(
            select(AuditLog)
            .where(
                AuditLog.incident_id.is_(None),
                AuditLog.action.in_(WINDOW_ACTIONS),
                AuditLog.created_at >= incident.created_at,
                AuditLog.created_at <= window_end,
            )
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        )
        .scalars()
        .all()
    )
    export_rows = list(
        db.execute(
            select(EvidenceExport)
            .where(EvidenceExport.incident_id == incident.id)
            .order_by(EvidenceExport.generated_at.desc(), EvidenceExport.id.desc())
            .limit(10)
        )
        .scalars()
        .all()
    )

    items: List[Dict[str, Any]] = []
    seq = 0

    def add(
        *,
        item_id: str,
        layer: str,
        kind: str,
        at: Optional[datetime],
        title: str,
        detail: str = "",
        actor: str = "",
        tone: str = "neutral",
        run: Optional[Dict[str, Any]] = None,
        facts: Optional[List[str]] = None,
        samples: Optional[List[Dict[str, Any]]] = None,
        step: Optional[Dict[str, Any]] = None,
        audit: Optional[Dict[str, Any]] = None,
    ) -> None:
        nonlocal seq
        at_dt = to_naive_utc(at)
        if at_dt is None:
            return
        seq += 1
        ref = run or {}
        items.append(
            {
                "id": item_id,
                "layer": layer,
                "layer_label": LAYER_LABELS.get(layer, layer),
                "kind": kind,
                "at": _iso(at_dt),
                "at_utc": format_utc(at_dt),
                "at_cst": format_cst(at_dt),
                "title": title,
                "detail": detail or "",
                "actor": actor or "",
                "actor_label": actor_label(actor),
                "tone": tone,
                "run_no": ref.get("run_no") or "",
                "runbook_name": ref.get("runbook_name") or "",
                "facts": facts or [],
                "samples": samples or [],
                "step": step,
                "audit": audit,
                "_dt": at_dt,
                "_order": LAYER_ORDER.get(layer, 9),
                "_seq": seq,
            }
        )

    # ---- 事件层：非 runbook_* 的 IncidentEvent（计划/审批/执行事件由下面的层从记录重建，避免重复）。
    for ev in events:
        event_type = ev.event_type or ""
        if event_type.startswith("runbook_"):
            continue
        add(
            item_id="evt-" + str(ev.id),
            layer="event",
            kind="event",
            at=ev.created_at,
            title=EVENT_TYPE_LABELS.get(event_type, event_type or "事件"),
            detail=ev.message or "",
            actor=ev.actor or "",
            tone=EVENT_TONES.get(event_type, "neutral"),
        )

    # ---- 审批层 / 执行层：按计划重建（而不是重复读 runbook_* 事件）。
    for model, run in zip(run_models, runs):
        ref = {"run_no": run.get("run_no"), "runbook_name": run.get("runbook_name")}
        runbook_title = run.get("runbook_title") or run.get("runbook_name") or "预案"
        risk_label = run.get("risk_label") or ""
        destructive_text = "破坏性" if run.get("destructive") else "只读"
        quorum = run.get("quorum") or 0

        add(
            item_id="plan-" + str(run.get("run_no")),
            layer="approval",
            kind="planned",
            at=model.created_at,
            title="生成处置计划",
            detail="预案《" + str(runbook_title) + "》" + str(risk_label) + " · " + destructive_text + "；已生成 dry-run 快照，尚未执行。",
            actor=run.get("created_by") or "",
            tone="neutral",
            run=ref,
            facts=["快照 SHA-256：" + _short(run.get("snapshot_sha256"), 16)],
        )
        if model.requested_at:
            request_detail = "已提交四眼审批：需 " + str(quorum) + " 名审批人通过，审批窗口 30 分钟。"
            if run.get("break_glass"):
                request_detail += " Break-glass 放行：" + str(run.get("break_glass_reason") or "已声明原因")
            add(
                item_id="req-" + str(run.get("run_no")),
                layer="approval",
                kind="approval_requested",
                at=model.requested_at,
                title="提交四眼审批",
                detail=request_detail,
                actor=run.get("requested_by") or "",
                tone="info",
                run=ref,
                facts=[
                    "审批截止：" + str(format_utc(_parse_iso(run.get("approval_expires_at"))) or "—") + " UTC",
                ],
            )
        approved_so_far = 0
        for approval in run.get("approvals") or []:
            at_dt = _parse_iso(approval.get("created_at"))
            decision = approval.get("decision") or ""
            note = (approval.get("note") or "").strip()
            if decision == "approved":
                approved_so_far += 1
                vote_detail = "累计 " + str(approved_so_far) + "/" + str(quorum) + " 票通过；审批意见：" + (note or "未填写")
                tone = "ok"
                vote_title = "审批通过"
            else:
                vote_detail = "审批意见：" + (note or "未填写驳回原因")
                tone = "danger"
                vote_title = "审批驳回"
            add(
                item_id="vote-" + str(approval.get("id")),
                layer="approval",
                kind="vote",
                at=at_dt,
                title=vote_title,
                detail=vote_detail,
                actor=approval.get("approver") or "",
                tone=tone,
                run=ref,
            )
        if model.approved_at:
            add(
                item_id="appr-" + str(run.get("run_no")),
                layer="approval",
                kind="approval_approved",
                at=model.approved_at,
                title="四眼审批通过",
                detail="四眼审批通过（" + str(quorum) + "/" + str(quorum) + " 票）；执行窗口 30 分钟，由发起人或管理员发起执行请求。",
                actor="system:workflow",
                tone="ok",
                run=ref,
                facts=[
                    "执行截止：" + str(format_utc(_parse_iso(run.get("execution_expires_at"))) or "—") + " UTC",
                ],
            )
        if model.rejected_at:
            add(
                item_id="rej-" + str(run.get("run_no")),
                layer="approval",
                kind="approval_rejected",
                at=model.rejected_at,
                title="审批驳回",
                detail="审批驳回：" + str(run.get("reject_reason") or "未填写驳回原因"),
                actor=run.get("rejected_by") or "",
                tone="danger",
                run=ref,
            )
        if model.expired_at:
            add(
                item_id="exp-" + str(run.get("run_no")),
                layer="approval",
                kind="run_expired",
                at=model.expired_at,
                title="计划过期",
                detail="审批窗口或执行窗口超时，计划自动过期并写入审计链。",
                actor="system:workflow",
                tone="warn",
                run=ref,
            )

        if model.execution_requested_at:
            exec_detail = "值班员发起执行请求，等待执行器领取；执行器领取后会在数秒内执行并回写结果。"
            if (run.get("execution_note") or "").strip():
                exec_detail += " 执行说明：" + run.get("execution_note").strip()
            add(
                item_id="exreq-" + str(run.get("run_no")),
                layer="execution",
                kind="execution_requested",
                at=model.execution_requested_at,
                title="请求执行",
                detail=exec_detail,
                actor=run.get("execution_requested_by") or "",
                tone="info",
                run=ref,
            )
        if model.execution_started_at:
            add(
                item_id="exstart-" + str(run.get("run_no")),
                layer="execution",
                kind="execution_started",
                at=model.execution_started_at,
                title="执行器开始执行",
                detail="执行器领取计划并开始执行（第 " + str(run.get("execution_attempts") or 1) + " 次尝试）；按快照步骤逐条执行，验证失败时按预案自动回滚。",
                actor=run.get("executed_by") or "executor:dutyflow",
                tone="info",
                run=ref,
            )
        for step in run.get("steps") or []:
            at_dt = _parse_iso(step.get("started_at")) or _parse_iso(step.get("finished_at"))
            step_status = step.get("status") or "pending"
            if at_dt is None:
                if step_status == "pending":
                    continue
                at_dt = _parse_iso(run.get("execution_finished_at")) or model.execution_started_at
            action_label = step.get("action_label") or step.get("action") or "动作"
            target = step.get("target") or ""
            detail_parts: List[str] = [str(action_label) + ((" · " + str(target)) if target else "")]
            if step.get("error"):
                detail_parts.append("错误：" + str(step.get("error")))
            elif step_status == "skipped":
                detail_parts.append("未触发 / 前置步骤失败，未执行")
            add(
                item_id="step-" + str(step.get("id")),
                layer="execution",
                kind="step",
                at=at_dt,
                title=step.get("title") or "执行步骤",
                detail="；".join(detail_parts),
                actor="executor:dutyflow",
                tone=STEP_STATUS_TONES.get(step_status, "neutral"),
                run=ref,
                facts=_step_facts(step),
                samples=_step_samples(step),
                step={
                    "phase_label": step.get("phase_label") or "",
                    "status": step_status,
                    "status_label": step.get("status_label") or step_status,
                    "status_tone": step.get("status_tone") or STEP_STATUS_TONES.get(step_status, "neutral"),
                    "action_label": action_label,
                    "target": target,
                    "error": step.get("error") or "",
                    "duration_ms": step.get("duration_ms"),
                },
            )
        if model.execution_finished_at:
            run_status = run.get("status") or ""
            if run_status == "succeeded":
                add(
                    item_id="exfin-" + str(run.get("run_no")),
                    layer="execution",
                    kind="execution_succeeded",
                    at=model.execution_finished_at,
                    title="执行完成并通过验证",
                    detail="全部步骤与验证通过，执行结果已回写审计链与时间线。",
                    actor=run.get("executed_by") or "executor:dutyflow",
                    tone="ok",
                    run=ref,
                )
            elif run_status == "rolled_back":
                add(
                    item_id="exfin-" + str(run.get("run_no")),
                    layer="execution",
                    kind="execution_rolled_back",
                    at=model.execution_finished_at,
                    title="验证未通过，自动回滚止损",
                    detail=str(run.get("rollback_reason") or "验证未通过，已按预案自动回滚。"),
                    actor=run.get("executed_by") or "executor:dutyflow",
                    tone="warn",
                    run=ref,
                )
            elif run_status == "failed":
                add(
                    item_id="exfin-" + str(run.get("run_no")),
                    layer="execution",
                    kind="execution_failed",
                    at=model.execution_finished_at,
                    title="执行失败，需人工介入",
                    detail=str(run.get("execution_error") or "执行失败，需人工介入。"),
                    actor=run.get("executed_by") or "executor:dutyflow",
                    tone="danger",
                    run=ref,
                )

    # ---- 治理层：冻结覆盖（按事故时间窗取）+ 绑定本事故的复盘/导出审计。
    bound_gov = [row for row in audit_rows if row.action in GOVERNANCE_BOUND_ACTIONS]
    gov_rows = sorted(list(window_rows) + bound_gov, key=lambda row: (to_naive_utc(row.created_at), row.id))
    for row in gov_rows:
        gov_title, gov_detail, gov_facts = _governance_detail(row)
        if row.action in ("config.change_window_override",):
            gov_tone = "warn"
        elif row.action == "evidence.exported":
            payload = row.payload_json if isinstance(row.payload_json, dict) else {}
            gov_tone = "ok" if payload.get("audit_valid_at_export") else "danger"
        else:
            gov_tone = "info"
        add(
            item_id="gov-" + str(row.id),
            layer="governance",
            kind="governance",
            at=row.created_at,
            title=gov_title,
            detail=gov_detail,
            actor=row.actor or "",
            tone=gov_tone,
            facts=gov_facts,
            audit={"id": row.id, "action": row.action or "", "entry_hash": row.entry_hash or ""},
        )

    # ---- 审计层：绑定本事故的全部审计行（完整 payload 与哈希），默认在「审计」过滤下查看。
    for row in audit_rows:
        action = row.action or ""
        action_label = AUDIT_ACTION_LABELS.get(action, action or "审计记录")
        if action in ("config.change_window_override",):
            audit_tone = "warn"
        elif action in ("approval.rejected", "runbook.execution_failed", "runbook.rollback_started"):
            audit_tone = "danger"
        elif action in (
            "incident.resolved",
            "alert.resolved",
            "approval.approved",
            "runbook.execution_succeeded",
            "runbook.execution_rolled_back",
        ):
            audit_tone = "ok"
        else:
            audit_tone = "neutral"
        payload = row.payload_json if isinstance(row.payload_json, dict) else {}
        add(
            item_id="aud-" + str(row.id),
            layer="audit",
            kind="audit",
            at=row.created_at,
            title=action_label,
            detail=_audit_summary(row),
            actor=row.actor or "",
            tone=audit_tone,
            audit={
                "id": row.id,
                "action": action,
                "action_label": action_label,
                "entry_hash": row.entry_hash or "",
                "entry_hash_short": _short(row.entry_hash, 12),
                "prev_hash_short": _short(row.prev_hash, 12),
                "payload": payload,
            },
        )

    items.sort(key=lambda item: (item["_dt"], item["_order"], item["_seq"]))
    layer_counts: Dict[str, int] = {key: 0 for key in LAYER_ORDER}
    for item in items:
        layer_counts[item["layer"]] = layer_counts.get(item["layer"], 0) + 1
        item.pop("_dt", None)
        item.pop("_order", None)
        item.pop("_seq", None)
    narrative_count = sum(layer_counts.get(key, 0) for key in NARRATIVE_LAYERS)
    layers: List[Dict[str, Any]] = [{"key": "all", "label": "全部", "count": narrative_count}]
    for key in ("event", "approval", "execution", "governance", "audit"):
        layers.append({"key": key, "label": LAYER_LABELS[key], "count": layer_counts.get(key, 0)})

    sev_label, sev_tone = SEVERITY_META.get(incident.severity or "", (incident.severity or "—", "neutral"))
    stat_label, stat_tone = STATUS_META.get(incident.status or "", (incident.status or "—", "neutral"))
    duration_label = format_duration(incident.created_at, to_naive_utc(incident.resolved_at) or stamp)
    steps_total = sum(len(run.get("steps") or []) for run in runs)
    approvals_total = sum(len(run.get("approvals") or []) for run in runs)

    valid, entries, broken_at, reason = verify_audit_chain(db)
    tip = (
        db.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(1)).scalars().first()
    )
    chain_tip = None
    if tip is not None:
        chain_tip = {
            "id": tip.id,
            "entry_hash": tip.entry_hash or "",
            "short": _short(tip.entry_hash, 12),
            "created_at": _iso(tip.created_at),
            "created_at_utc": format_utc(tip.created_at),
            "created_at_cst": format_cst(tip.created_at),
        }

    pm = get_postmortem(db, incident.id)
    postmortem = postmortem_to_dict(pm)
    postmortem["missing_fields"] = missing_fields(postmortem)
    postmortem["missing_labels"] = missing_labels(postmortem)

    incident_summary = {
        "id": incident.id,
        "incident_no": incident.incident_no,
        "title": incident.title,
        "summary": incident.summary or "",
        "service": incident.service or "",
        "source": incident.source or "",
        "severity": incident.severity or "",
        "severity_label": sev_label,
        "severity_tone": sev_tone,
        "status": incident.status or "",
        "status_label": stat_label,
        "status_tone": stat_tone,
        "lifecycle_label": LIFECYCLE_LABELS.get(incident.status or "", stat_label),
        "duration_label": duration_label,
        "created_at": _iso(incident.created_at),
        "created_at_utc": format_utc(incident.created_at),
        "created_at_cst": format_cst(incident.created_at),
        "acknowledged_at": _iso(incident.acknowledged_at),
        "acknowledged_at_utc": format_utc(incident.acknowledged_at),
        "acknowledged_at_cst": format_cst(incident.acknowledged_at),
        "resolved_at": _iso(incident.resolved_at),
        "resolved_at_utc": format_utc(incident.resolved_at),
        "resolved_at_cst": format_cst(incident.resolved_at),
        "updated_at": _iso(incident.updated_at),
        "updated_at_utc": format_utc(incident.updated_at),
        "updated_at_cst": format_cst(incident.updated_at),
        "alerts": [
            {
                "id": alert.id,
                "alertname": alert.alertname or "",
                "severity": alert.severity or "",
                "severity_label": SEVERITY_META.get(alert.severity or "", (alert.severity or "—", "neutral"))[0],
                "status": alert.status or "",
                "fingerprint": alert.fingerprint or "",
                "starts_at": _iso(alert.starts_at),
                "ends_at": _iso(alert.ends_at),
                "received_at": _iso(alert.received_at),
                "received_at_utc": format_utc(alert.received_at),
                "received_at_cst": format_cst(alert.received_at),
                "summary": (alert.annotations_json or {}).get("summary", "") if isinstance(alert.annotations_json, dict) else "",
                "description": (alert.annotations_json or {}).get("description", "") if isinstance(alert.annotations_json, dict) else "",
                "labels": alert.labels_json if isinstance(alert.labels_json, dict) else {},
                "generator_url": alert.generator_url or "",
            }
            for alert in alerts
        ],
        "counts": {
            "events": len(events),
            "runs": len(runs),
            "steps": steps_total,
            "approvals": approvals_total,
            "audit": len(audit_rows),
        },
    }

    return {
        "generated_at": _iso(stamp),
        "generated_at_utc": format_utc(stamp),
        "generated_at_cst": format_cst(stamp),
        "disclaimer": DISCLAIMER,
        "incident": incident_summary,
        "timeline": items,
        "layers": layers,
        "narrative_count": narrative_count,
        "runs": runs,
        "audit": {
            "valid": bool(valid),
            "entries": entries,
            "incident_entries": len(audit_rows),
            "broken_at": broken_at,
            "reason": reason,
            "chain_tip": chain_tip,
            "checked_at": _iso(stamp),
            "checked_at_utc": format_utc(stamp),
            "checked_at_cst": format_cst(stamp),
        },
        "postmortem": postmortem,
        "exports": [
            {
                "export_no": row.export_no,
                "generated_by": row.generated_by or "",
                "format": row.format or "json",
                "file_count": row.file_count or 0,
                "bundle_bytes": row.bundle_bytes or 0,
                "bundle_sha256": row.bundle_sha256 or "",
                "manifest_sha256": row.manifest_sha256 or "",
                "audit_valid": bool(row.audit_valid),
                "audit_broken_at": row.audit_broken_at,
                "audit_append_skipped": bool(row.audit_append_skipped),
                "generated_at": _iso(row.generated_at),
                "generated_at_utc": format_utc(row.generated_at),
                "generated_at_cst": format_cst(row.generated_at),
            }
            for row in export_rows
        ],
    }

