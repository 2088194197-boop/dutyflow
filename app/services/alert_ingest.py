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


def _duplicate_response(incident: Incident) -> WebhookResponse:
    return WebhookResponse(
        status="accepted",
        duplicate=True,
        incident_id=incident.id,
        incident_no=incident.incident_no,
        alerts_created=0,
        message="重复告警已合并到已有事故，不重复建单",
    )


def ingest_alertmanager(
    db: Session,
    payload: AlertmanagerWebhook,
    dedupe: DedupeStore,
    ttl_seconds: int,
) -> WebhookResponse:
    """Alertmanager webhook -> 事故单、告警明细、时间线、审计链。

    M1 约定：
    - 只处理 firing 告警；整组均为 resolved 时返回 ignored（状态机在 M2 完善）。
    - 以 Alertmanager groupKey（缺省用 firing 告警指纹排序拼接）做 Redis 去重。
    - DB 的 incidents.source_key 唯一约束是最终兜底，避免 Redis 过期/重启后重复建单。
    """
    firing = [alert for alert in payload.alerts if alert.status == "firing"]
    if not firing:
        return WebhookResponse(
            status="ignored",
            duplicate=False,
            message="没有 firing 告警；resolved 生命周期在 M2 接入",
        )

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
        return _duplicate_response(existing)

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

    return WebhookResponse(
        status="accepted",
        duplicate=False,
        incident_id=incident.id,
        incident_no=incident.incident_no,
        alerts_created=alerts_created,
    )
