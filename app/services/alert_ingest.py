import hashlib
import json
import logging
import secrets
from datetime import datetime
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..audit import append_audit
from ..dedupe import DedupeStore
from ..messaging import emit_incident_event
from ..models import Alert, Incident, IncidentEvent
from ..schemas import AlertmanagerAlert, AlertmanagerWebhook, WebhookResponse
from ..timeutil import to_naive_utc, utcnow

logger = logging.getLogger(__name__)

SEVERITY_ORDER = {"info": 0, "warning": 1, "critical": 2}


class IngestInProgress(RuntimeError):
    """同一告警组正在被另一个请求处理；调用方应返回 409 让 Alertmanager 重试。"""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _alert_fingerprint(alert: AlertmanagerAlert) -> str:
    if alert.fingerprint:
        return alert.fingerprint[:128]
    return _sha256(_canonical_json({"labels": alert.labels, "annotations": alert.annotations}))


def _alert_time(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    naive = to_naive_utc(value)
    if naive is None or naive.year < 2000:
        # Alertmanager 用 0001-01-01 表示“未设置”，不要写进 MySQL DATETIME。
        return None
    return naive


def _first_nonempty(*values: Optional[str]) -> Optional[str]:
    for value in values:
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _existing_incident(db: Session, source_key: str) -> Optional[Incident]:
    return db.execute(
        select(Incident).where(Incident.source_key == source_key)
    ).scalar_one_or_none()


def _duplicate_response(incident: Incident, alerts_resolved: int = 0) -> WebhookResponse:
    message = "重复告警已合并到已有事故，不重复建单"
    if alerts_resolved:
        message += f"，并记录 {alerts_resolved} 条告警恢复"
    return WebhookResponse(
        status="accepted",
        duplicate=True,
        incident_id=incident.id,
        incident_no=incident.incident_no,
        alerts_created=0,
        alerts_resolved=alerts_resolved,
        message=message,
    )


def _find_incident_for_resolved(
    db: Session, source_key: str, fingerprints: list
) -> Optional[Incident]:
    """resolved 通知按 groupKey 找事故；找不到时按指纹回溯最近关联的事故。"""
    incident = _existing_incident(db, source_key)
    if incident is not None:
        return incident
    if not fingerprints:
        return None
    return (
        db.execute(
            select(Incident)
            .join(Alert, Alert.incident_id == Incident.id)
            .where(Alert.fingerprint.in_(fingerprints))
            .order_by(Alert.id.desc())
            .limit(1)
        )
        .scalars()
        .first()
    )


def _apply_resolved_alerts(
    db: Session, incident: Incident, resolved: list, now: Optional[datetime] = None
) -> int:
    """把 payload 里的 resolved 告警落到已有事故：更新 Alert、写时间线与审计。

    返回本次新标记为 resolved 的告警条数；重复的 resolved 通知不会重复记账。
    不改变事故状态：事故关闭必须由值班员显式 resolve。
    """
    if not resolved:
        return 0
    now = now or utcnow()
    rows = list(
        db.execute(select(Alert).where(Alert.incident_id == incident.id)).scalars().all()
    )
    by_fp = {row.fingerprint: row for row in rows}
    pairs = {}
    for alert in resolved:
        fp = _alert_fingerprint(alert)
        if fp not in pairs:
            pairs[fp] = alert

    updated_fps = []
    updated_names = []
    for fp, alert in pairs.items():
        row = by_fp.get(fp)
        if row is None or row.status == "resolved":
            continue
        ends_at = _alert_time(alert.endsAt) or now
        row.status = "resolved"
        row.ends_at = ends_at
        updated_fps.append(fp)
        updated_names.append(row.alertname)
        db.add(
            IncidentEvent(
                incident_id=incident.id,
                event_type="alert_resolved",
                actor="system:alertmanager",
                message=f"告警已恢复：{row.alertname}（{row.severity}）",
                payload_json={
                    "fingerprint": fp,
                    "alertname": row.alertname,
                    "severity": row.severity,
                    "ends_at": ends_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "incident_status": incident.status,
                },
                created_at=now,
            )
        )

    if not updated_fps:
        return 0

    incident.updated_at = now
    append_audit(
        db,
        action="alert.resolved",
        actor="system:alertmanager",
        incident_id=incident.id,
        payload={
            "incident_no": incident.incident_no,
            "fingerprints": sorted(updated_fps),
            "alertnames": sorted(updated_names),
            "incident_status": incident.status,
            "note": "告警恢复不自动关闭事故，需值班员显式 resolve",
        },
    )
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    return len(updated_fps)


def _handle_resolved_only(
    db: Session, payload: AlertmanagerWebhook, resolved: list
) -> WebhookResponse:
    fingerprints = sorted({_alert_fingerprint(alert) for alert in resolved})
    raw_group_key = (payload.groupKey or "").strip() or "|".join(fingerprints)
    source_key = _sha256(raw_group_key)
    incident = _find_incident_for_resolved(db, source_key, fingerprints)
    if incident is None:
        return WebhookResponse(
            status="ignored",
            duplicate=False,
            message="告警已恢复，但未找到匹配的事故记录；resolved 通知不单独建档",
        )
    updated = _apply_resolved_alerts(db, incident, resolved, utcnow())
    if updated == 0:
        return WebhookResponse(
            status="accepted",
            duplicate=True,
            incident_id=incident.id,
            incident_no=incident.incident_no,
            alerts_resolved=0,
            message="告警恢复通知已记录过，不重复写入",
        )
    return WebhookResponse(
        status="accepted",
        duplicate=False,
        incident_id=incident.id,
        incident_no=incident.incident_no,
        alerts_resolved=updated,
        message=f"已记录 {updated} 条告警恢复；事故仍需值班员显式标记恢复",
    )


def ingest_alertmanager(
    db: Session,
    payload: AlertmanagerWebhook,
    dedupe: DedupeStore,
    ttl_seconds: int,
) -> WebhookResponse:
    """Alertmanager webhook -> 事故单、告警明细、时间线、审计链。

    M2 约定：
    - firing 告警沿用 M1：以 Alertmanager groupKey（缺省用 firing 指纹排序拼接）做 Redis 去重，
      DB 的 incidents.source_key 唯一约束是最终兜底。
    - resolved 告警不单独建单：定位已有事故后更新 Alert、写 alert_resolved 时间线与
      alert.resolved 审计；告警恢复不自动关闭事故。
    - 新事故提交后 best-effort 发布 incident.created 事件；发布失败不影响建单。
    """
    firing = [alert for alert in payload.alerts if alert.status == "firing"]
    resolved = [alert for alert in payload.alerts if alert.status == "resolved"]
    if not firing:
        if not resolved:
            return WebhookResponse(
                status="ignored",
                duplicate=False,
                message="载荷里没有可处理的 firing/resolved 告警",
            )
        return _handle_resolved_only(db, payload, resolved)

    fingerprints = sorted({_alert_fingerprint(alert) for alert in firing})
    raw_group_key = (payload.groupKey or "").strip() or "|".join(fingerprints)
    source_key = _sha256(raw_group_key)
    cache_key = f"dutyflow:alertgroup:{source_key}"

    existing = _existing_incident(db, source_key)
    if existing is not None:
        try:
            dedupe.set(cache_key, existing.incident_no, ttl_seconds)
        except Exception:
            logger.warning("redis dedupe refresh failed; DB backstop still protects", exc_info=True)
        resolved_count = _apply_resolved_alerts(db, existing, resolved) if resolved else 0
        return _duplicate_response(existing, resolved_count)

    claimed = dedupe.claim(cache_key, ttl_seconds)
    if not claimed:
        existing = _existing_incident(db, source_key)
        if existing is not None:
            return _duplicate_response(existing)
        # Redis 里有 key 但 DB 还没落库：可能是并发请求，也可能是上次崩溃/回滚留下的残留。
        # 释放后重抢一次；仍抢不到说明另一个请求正在处理，交给调用方 409 重试。
        dedupe.release(cache_key)
        if not dedupe.claim(cache_key, ttl_seconds):
            raise IngestInProgress("同一告警组正在处理中，请稍后重试")

    first = firing[0]
    service = (
        _first_nonempty(
            payload.commonLabels.get("service"),
            payload.groupLabels.get("service"),
            first.labels.get("service"),
        )
        or "unknown"
    )[:128]
    summary_text = (
        _first_nonempty(
            payload.commonAnnotations.get("summary"),
            *(alert.annotations.get("summary") for alert in firing),
            first.labels.get("alertname"),
            "未命名告警",
        )
        or "未命名告警"
    )
    description = (
        _first_nonempty(
            payload.commonAnnotations.get("description"),
            *(alert.annotations.get("description") for alert in firing),
            summary_text,
        )
        or summary_text
    )
    severity_values = [alert.labels.get("severity", "").strip().lower() for alert in firing]
    severity = max(severity_values, key=lambda value: SEVERITY_ORDER.get(value, 1))
    if severity not in SEVERITY_ORDER:
        severity = "warning"

    title = f"{service}: {summary_text}" if service != "unknown" else summary_text
    title = title[:255]
    now = utcnow()
    incident_no = f"INC-{now:%Y%m%d}-{secrets.token_hex(3).upper()}"

    try:
        incident = Incident(
            incident_no=incident_no,
            title=title,
            summary=description,
            severity=severity,
            status="open",
            service=service,
            source="alertmanager",
            source_key=source_key,
            created_at=now,
            updated_at=now,
        )
        db.add(incident)
        db.flush()  # 拿到 incident.id

        db.add(
            IncidentEvent(
                incident_id=incident.id,
                event_type="incident_created",
                actor="system:alertmanager",
                message="事故已由 Alertmanager 告警自动创建",
                payload_json={
                    "source_key": source_key,
                    "alert_count": len(firing),
                    "group_key": raw_group_key,
                },
                created_at=now,
            )
        )

        seen: set = set()
        alerts_created = 0
        for alert in firing:
            fingerprint = _alert_fingerprint(alert)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            alertname = (alert.labels.get("alertname") or "unknown")[:128]
            alert_severity = (alert.labels.get("severity") or "warning").strip().lower()[:16]
            db.add(
                Alert(
                    incident_id=incident.id,
                    fingerprint=fingerprint,
                    status="firing",
                    alertname=alertname,
                    severity=alert_severity,
                    labels_json=dict(alert.labels),
                    annotations_json=dict(alert.annotations),
                    starts_at=_alert_time(alert.startsAt),
                    ends_at=_alert_time(alert.endsAt),
                    received_at=now,
                    generator_url=alert.generatorURL,
                )
            )
            db.add(
                IncidentEvent(
                    incident_id=incident.id,
                    event_type="alert_received",
                    actor="system:alertmanager",
                    message=f"收到告警：{alertname}（{alert_severity}）",
                    payload_json={
                        "fingerprint": fingerprint,
                        "alertname": alertname,
                        "severity": alert_severity,
                        "labels": dict(alert.labels),
                    },
                    created_at=now,
                )
            )
            alerts_created += 1

        append_audit(
            db,
            action="incident.created",
            actor="system:alertmanager",
            incident_id=incident.id,
            payload={
                "incident_no": incident_no,
                "source_key": source_key,
                "title": title,
                "severity": severity,
                "service": service,
                "alert_fingerprints": sorted(seen),
                "alert_count": alerts_created,
            },
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        dedupe.release(cache_key)
        existing = _existing_incident(db, source_key)
        if existing is not None:
            return _duplicate_response(existing)
        raise
    except Exception:
        db.rollback()
        dedupe.release(cache_key)
        raise

    try:
        dedupe.set(cache_key, incident.incident_no, ttl_seconds)
    except Exception:
        # 事故已经提交；Redis 写失败只影响后续去重速度，DB 唯一约束仍会兜底。
        logger.warning("redis dedupe set failed after commit", exc_info=True)

    emit_incident_event(
        "incident.created",
        incident_id=incident.id,
        incident_no=incident.incident_no,
        title=incident.title,
        service=incident.service,
        severity=incident.severity,
        status="open",
        actor="system:alertmanager",
        message=f"新事故已建档：{incident.incident_no} · {incident.title}（{incident.severity}/{incident.service}）",
        note=incident.summary,
        alert_count=alerts_created,
    )

    return WebhookResponse(
        status="accepted",
        duplicate=False,
        incident_id=incident.id,
        incident_no=incident.incident_no,
        alerts_created=alerts_created,
    )
