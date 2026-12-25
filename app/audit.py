import hashlib
import json
from datetime import datetime
from typing import Any, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import AuditChainState, AuditLog
from .timeutil import utcnow

GENESIS_HASH = "0" * 64


class AuditChainIntegrityError(RuntimeError):
    """审计链状态行缺失但已有历史记录：拒绝静默重建链头，避免删尾记录被洗白。"""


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


def _chain_head(db: Session) -> Tuple[str, int, int]:
    """从现有审计记录推算链头（兼容 M4 之前已存在、尚未建状态行的数据库）。"""
    last = db.execute(
        select(AuditLog).order_by(AuditLog.id.desc()).limit(1)
    ).scalar_one_or_none()
    count = db.execute(select(func.count()).select_from(AuditLog)).scalar_one()
    if last is None:
        return GENESIS_HASH, 0, 0
    return last.entry_hash, int(last.id), int(count)


def _lock_chain_state(db: Session) -> AuditChainState:
    """锁定审计链状态行。MySQL 用 SELECT ... FOR UPDATE；SQLite 由 BEGIN IMMEDIATE 串行化。"""
    state = db.execute(
        select(AuditChainState).where(AuditChainState.id == 1).with_for_update()
    ).scalar_one_or_none()
    if state is not None:
        return state

    last_hash, last_id, count = _chain_head(db)
    if count > 0:
        # M4 起状态行是防删尾的锚点：004 迁移会为历史记录回填状态行；
        # 运行期若状态行消失且库里仍有记录，宁可失败也不按现存记录重建链头。
        raise AuditChainIntegrityError(
            f"审计链状态行缺失，但已存在 {count} 条审计记录；拒绝重建链头，请排查状态行是否被删除"
        )
    state = AuditChainState(
        id=1,
        last_hash=last_hash,
        last_id=last_id,
        entries=count,
        updated_at=utcnow(),
    )
    try:
        with db.begin_nested():
            db.add(state)
            db.flush()
    except IntegrityError:
        # 两个进程同时首次初始化：另一个已经插入，重新加锁读取。
        state = db.execute(
            select(AuditChainState).where(AuditChainState.id == 1).with_for_update()
        ).scalar_one()
    return state


def append_audit(
    db: Session,
    *,
    action: str,
    actor: str,
    payload: dict,
    incident_id: Optional[int] = None,
) -> AuditLog:
    """追加一条 hash-chain 审计记录；调用方负责 commit。

    M4 起在写入前锁定 audit_chain_state 单行（MySQL: SELECT ... FOR UPDATE；
    SQLite: BEGIN IMMEDIATE），确保并发写入时 prev_hash 一定指向真正的链尾，
    不会出现两条记录引用同一个前驱的“分叉链”。"""
    state = _lock_chain_state(db)
    prev_hash = state.last_hash or GENESIS_HASH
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
    state.last_hash = entry.entry_hash
    state.last_id = entry.id
    state.entries = int(state.entries or 0) + 1
    state.updated_at = created_at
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

    # 链本身连续且每条 hash 可复算后，再核对链状态行：防止尾部记录被整段删除/替换。
    state = db.get(AuditChainState, 1)
    if state is None:
        if entries:
            return (
                False,
                len(entries),
                entries[-1].id,
                "审计链状态行缺失：无法确认记录是否被截断，状态行可能被删除或历史迁移未完成",
            )
        return True, 0, None, None
    if state is not None:
        last_hash = entries[-1].entry_hash if entries else GENESIS_HASH
        state_ok = (
            int(state.entries or 0) == len(entries)
            and (state.last_hash or GENESIS_HASH) == last_hash
        )
        if not state_ok:
            anchor = int(state.last_id or 0)
            if anchor <= 0 or anchor > (entries[-1].id if entries else 0):
                anchor = entries[-1].id if entries else None
            return (
                False,
                len(entries),
                anchor,
                f"审计链状态与记录不一致：状态行记录 {state.entries} 条，实际 {len(entries)} 条，可能有记录被删除或绕过链写入",
            )
    return True, len(entries), None, None
