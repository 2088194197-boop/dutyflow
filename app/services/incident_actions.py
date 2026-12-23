"""事故值班状态机（M2）：open -> acknowledged -> resolved。

规则：
- 只有 open 可以确认接手（acknowledge）；acknowledged 再确认返回 already_acknowledged。
- open / acknowledged 都可以标记恢复（resolve）；open 直接恢复时补记 acknowledged_at（implicit_ack）。
- resolved 之后不能再操作，返回 already_resolved。
- 每次流转都在同一事务里写时间线事件 + 审计链条目，提交后再 best-effort 发 MQ 事件。
- actor 来自登录会话（user:<username>），不接受客户端伪造的 X-Actor。
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy.orm import Session

from ..audit import append_audit
from ..messaging import emit_incident_event
from ..models import Incident, IncidentEvent
from ..timeutil import utcnow

logger = logging.getLogger(__name__)

NOTE_MAX_LEN = 300


class IncidentNotFound(LookupError):
    """事故不存在。"""


class TransitionConflict(RuntimeError):
    """当前状态不允许该流转；code 用于表单 notice 与 API 409 文案。"""

    def __init__(self, code: str, current_status: str, message: str):
        super().__init__(message)
        self.code = code
        self.current_status = current_status


def normalize_note(note: Optional[str]) -> Optional[str]:
    text = (note or "").strip()
    if not text:
        return None
    return text[:NOTE_MAX_LEN]


def _event_message(prefix: str, note: Optional[str]) -> str:
    return f"{prefix}：{note}" if note else prefix


def acknowledge_incident(
    db: Session,
    incident_id: int,
    *,
    actor: str,
    note: Optional[str] = None,
    ip: Optional[str] = None,
) -> Incident:
    """open -> acknowledged，记录首次响应时间、时间线、审计与事件。"""
    incident = db.get(Incident, incident_id)
    if incident is None:
        raise IncidentNotFound(f"incident {incident_id} not found")
    if incident.status == "resolved":
        raise TransitionConflict("already_resolved", incident.status, "incident is already resolved")
    if incident.status == "acknowledged":
        raise TransitionConflict(
            "already_acknowledged", incident.status, "incident is already acknowledged"
        )
    if incident.status != "open":
        raise TransitionConflict(
            "invalid_state", incident.status, f"incident in status {incident.status} cannot be acknowledged"
        )

    clean_note = normalize_note(note)
    now = utcnow()
    from_status = incident.status
    incident.status = "acknowledged"
    incident.acknowledged_at = now
    incident.updated_at = now
    db.add(
        IncidentEvent(
            incident_id=incident.id,
            event_type="incident_acknowledged",
            actor=actor,
            message=_event_message("值班员确认接手", clean_note),
            payload_json={
                "from_status": from_status,
                "to_status": "acknowledged",
                "note": clean_note,
                "ip": ip,
            },
            created_at=now,
        )
    )
    append_audit(
        db,
        action="incident.acknowledged",
        actor=actor,
        incident_id=incident.id,
        payload={
            "incident_no": incident.incident_no,
            "from_status": from_status,
            "to_status": "acknowledged",
            "note": clean_note,
            "ip": ip,
        },
    )
    db.commit()

    emit_incident_event(
        "incident.acknowledged",
        incident_id=incident.id,
        incident_no=incident.incident_no,
        title=incident.title,
        service=incident.service,
        severity=incident.severity,
        status="acknowledged",
        actor=actor,
        message=f"事故已确认接手：{incident.incident_no}（操作者 {actor}）",
        note=clean_note,
    )
    return incident


def resolve_incident(
    db: Session,
    incident_id: int,
    *,
    actor: str,
    note: Optional[str] = None,
    ip: Optional[str] = None,
) -> Incident:
    """open/acknowledged -> resolved，记录恢复时间、全程用时、时间线、审计与事件。"""
    incident = db.get(Incident, incident_id)
    if incident is None:
        raise IncidentNotFound(f"incident {incident_id} not found")
    if incident.status == "resolved":
        raise TransitionConflict("already_resolved", incident.status, "incident is already resolved")
    if incident.status not in ("open", "acknowledged"):
        raise TransitionConflict(
            "invalid_state", incident.status, f"incident in status {incident.status} cannot be resolved"
        )

    clean_note = normalize_note(note)
    now = utcnow()
    from_status = incident.status
    implicit_ack = incident.acknowledged_at is None
    if implicit_ack:
        incident.acknowledged_at = now
    incident.status = "resolved"
    incident.resolved_at = now
    incident.updated_at = now
    duration_seconds = max(0, int((now - incident.created_at).total_seconds()))

    db.add(
        IncidentEvent(
            incident_id=incident.id,
            event_type="incident_resolved",
            actor=actor,
            message=_event_message("值班员标记事故已恢复", clean_note),
            payload_json={
                "from_status": from_status,
                "to_status": "resolved",
                "note": clean_note,
                "ip": ip,
                "implicit_ack": implicit_ack,
                "duration_seconds": duration_seconds,
            },
            created_at=now,
        )
    )
    append_audit(
        db,
        action="incident.resolved",
        actor=actor,
        incident_id=incident.id,
        payload={
            "incident_no": incident.incident_no,
            "from_status": from_status,
            "to_status": "resolved",
            "note": clean_note,
            "ip": ip,
            "implicit_ack": implicit_ack,
            "duration_seconds": duration_seconds,
        },
    )
    db.commit()

    emit_incident_event(
        "incident.resolved",
        incident_id=incident.id,
        incident_no=incident.incident_no,
        title=incident.title,
        service=incident.service,
        severity=incident.severity,
        status="resolved",
        actor=actor,
        message=f"事故已恢复闭环：{incident.incident_no}（操作者 {actor}，用时 {duration_seconds} 秒）",
        note=clean_note,
    )
    return incident
