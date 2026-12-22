import hashlib
import json
from datetime import datetime
from typing import Any, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import AuditLog
from .timeutil import utcnow

GENESIS_HASH = "0" * 64


def canonical_json(payload: Any) -> str:
    """稳定序列化：排序 key、无多余空格、保留中文，保证验链时可复算。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _material(
    prev_hash: str,
    action: str,
    actor: str,
    incident_id: Optional[int],
    payload: Any,
    created_at: datetime,
) -> str:
    return "|".join(
        [
            prev_hash,
            action,
            actor,
            "" if incident_id is None else str(incident_id),
            canonical_json(payload),
            created_at.replace(microsecond=0).isoformat(timespec="seconds"),
        ]
    )


def append_audit(
    db: Session,
    *,
    action: str,
    actor: str,
    payload: dict,
    incident_id: Optional[int] = None,
) -> AuditLog:
    """追加一条 hash-chain 审计记录；调用方负责 commit。

    M1 单实例部署：取最后一条记录并 flush；M4 增加执行器前会改成行锁/串行队列，
    避免并发写入导致链分叉。
    """
    last = db.execute(
        select(AuditLog).order_by(AuditLog.id.desc()).limit(1)
    ).scalar_one_or_none()
    prev_hash = last.entry_hash if last is not None else GENESIS_HASH
    created_at = utcnow()
    entry = AuditLog(
        incident_id=incident_id,
        action=action,
        actor=actor,
        payload_json=payload,
        prev_hash=prev_hash,
        entry_hash="",
        created_at=created_at,
    )
    material = _material(prev_hash, action, actor, incident_id, payload, created_at)
    entry.entry_hash = hashlib.sha256(material.encode("utf-8")).hexdigest()
    db.add(entry)
    db.flush()
    return entry


def verify_audit_chain(
    db: Session,
) -> Tuple[bool, int, Optional[int], Optional[str]]:
    """从头复算整条审计链；返回 (是否有效, 记录数, 首个异常记录 id, 失败原因)。"""
    entries = db.execute(select(AuditLog).order_by(AuditLog.id.asc())).scalars().all()
    prev_hash = GENESIS_HASH
    for entry in entries:
        if entry.prev_hash != prev_hash:
            return (
                False,
                len(entries),
                entry.id,
                f"记录 #{entry.id} 的 prev_hash 与上一条不匹配",
            )
        material = _material(
            prev_hash,
            entry.action,
            entry.actor,
            entry.incident_id,
            entry.payload_json or {},
            entry.created_at,
        )
        expected = hashlib.sha256(material.encode("utf-8")).hexdigest()
        if expected != entry.entry_hash:
            return (
                False,
                len(entries),
                entry.id,
                f"记录 #{entry.id} 的 entry_hash 校验失败，内容可能被篡改",
            )
        prev_hash = entry.entry_hash
    return True, len(entries), None, None
