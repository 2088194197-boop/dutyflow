"""M5 证据包导出：把一次事故的完整证据打成可校验的 JSON / Markdown / ZIP。

导出时重新校验整条审计链，把校验结果与每个文件的 SHA-256 写进 `manifest.json`：
- `manifest_sha256 = sha256(manifest.json 的 UTF-8 字节)`；
- `bundle_sha256 = sha256(各内容文件 "path\\0sha256\\n" 依次拼接)`；
- 导出动作本身再写一条 `evidence.exported` 审计记录（GET 导出有副作用，属有意设计）。

如果审计链已经被破坏（或状态行缺失），导出仍会完成并标记 `audit_valid=false` / `broken_at`，
不会因为链异常而阻止取证；状态行缺失导致审计追加失败时标记 `audit_append_skipped=true`。
"""
from __future__ import annotations

import hashlib
import io
import json
import secrets
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..audit import (
    GENESIS_HASH,
    AuditChainIntegrityError,
    append_audit,
    canonical_json,
    verify_audit_chain,
)
from ..models import AuditLog, AuditChainState, EvidenceExport, Incident
from ..timeutil import format_cst, format_utc, to_naive_utc, utcnow
from .postmortem import render_postmortem_markdown
from .replay import build_replay, _iso as _replay_iso

SCHEMA = "dutyflow.evidence/v1"
ALGORITHM = "sha256(prev_hash|action|actor|incident_id|payload|created_at_iso)"

FILE_DESCRIPTIONS: List[tuple] = [
    ("incident.json", "incident", "事故档案：编号、标题、级别、状态、时间与告警载荷"),
    ("timeline.json", "timeline", "回放时间线：事件 / 审批 / 执行 / 治理 / 审计五层，UTC + 北京时间"),
    ("runs.json", "runs", "处置计划全量：runbook 快照、审批票、执行步骤结果与验证样本"),
    ("audit_incident.json", "audit", "绑定本事故的审计记录（完整 payload、prev_hash、entry_hash）"),
    ("audit_chain.json", "audit", "整条审计链逐条记录与链状态行，可独立复算"),
    ("audit_verify.json", "audit", "导出时点整链校验结果（valid / entries / broken_at / reason）"),
    ("postmortem.md", "postmortem", "复盘 Markdown（人工字段缺项显式标「待补充」）"),
]


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now_iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return to_naive_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _material_time(value: Optional[datetime]) -> str:
    if value is None:
        return ""
    return to_naive_utc(value).replace(microsecond=0).isoformat(timespec="seconds")


def _audit_entry(row: AuditLog) -> Dict[str, Any]:
    payload = row.payload_json if isinstance(row.payload_json, dict) else {}
    return {
        "id": row.id,
        "incident_id": row.incident_id,
        "action": row.action or "",
        "actor": row.actor or "",
        "payload": payload,
        "payload_canonical": canonical_json(payload),
        "prev_hash": row.prev_hash or "",
        "entry_hash": row.entry_hash or "",
        "created_at": _replay_iso(row.created_at),
        "created_at_utc": format_utc(row.created_at),
        "created_at_cst": format_cst(row.created_at),
        "created_at_material": _material_time(row.created_at),
    }


def _generate_export_no(db: Session, stamp: datetime) -> str:
    for _ in range(8):
        candidate = "EV-" + stamp.strftime("%Y%m%d") + "-" + secrets.token_hex(3).upper()
        exists = db.execute(
            select(EvidenceExport.id).where(EvidenceExport.export_no == candidate)
        ).first()
        if exists is None:
            return candidate
    return "EV-" + stamp.strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(4).upper()


def _json_text(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def build_evidence_bundle(
    db: Session,
    incident: Incident,
    *,
    actor: str,
    ip: str = "",
    now: Optional[datetime] = None,
    fmt: str = "json",
) -> Dict[str, Any]:
    """生成证据包并落库（evidence_exports + evidence.exported 审计）。只读事故数据，不改业务状态。"""
    stamp = to_naive_utc(now) or utcnow()
    export_no = _generate_export_no(db, stamp)
    actor = (actor or "system:unknown")[:64]

    # 1) 导出时点重新校验整条审计链（不能信任缓存/上次结果）。
    valid, entries, broken_at, reason = verify_audit_chain(db)
    checked_at = _now_iso(stamp)
    replay = build_replay(db, incident, now=stamp, include_snapshot=True)
    postmortem_md = render_postmortem_markdown(db, incident, replay, now=stamp)

    incident_rows = list(
        db.execute(
            select(AuditLog)
            .where(AuditLog.incident_id == incident.id)
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        )
        .scalars()
        .all()
    )
    chain_rows = list(db.execute(select(AuditLog).order_by(AuditLog.id.asc())).scalars().all())
    state = db.get(AuditChainState, 1)
    chain_tip = (replay.get("audit") or {}).get("chain_tip")
    missing_fields = list((replay.get("postmortem") or {}).get("missing_fields") or [])
    missing_labels = list((replay.get("postmortem") or {}).get("missing_labels") or [])

    incident_payload = {
        "schema": "dutyflow.evidence.incident/v1",
        "export_no": export_no,
        "generated_at": _now_iso(stamp),
        "generated_at_utc": format_utc(stamp),
        "generated_at_cst": format_cst(stamp),
        "incident": replay["incident"],
    }
    timeline_payload = {
        "schema": "dutyflow.evidence.timeline/v1",
        "export_no": export_no,
        "incident_no": incident.incident_no,
        "generated_at": _now_iso(stamp),
        "disclaimer": replay["disclaimer"],
        "layers": replay["layers"],
        "narrative_count": replay["narrative_count"],
        "timeline": replay["timeline"],
    }
    runs_payload = {
        "schema": "dutyflow.evidence.runs/v1",
        "export_no": export_no,
        "incident_no": incident.incident_no,
        "runs": replay["runs"],
    }
    audit_incident_payload = {
        "schema": "dutyflow.evidence.audit_incident/v1",
        "export_no": export_no,
        "incident_no": incident.incident_no,
        "audit_valid_at_export": bool(valid),
        "broken_at": broken_at,
        "reason": reason,
        "entries": [_audit_entry(row) for row in incident_rows],
    }
    audit_chain_payload = {
        "schema": "dutyflow.evidence.audit_chain/v1",
        "export_no": export_no,
        "algorithm": ALGORITHM,
        "genesis_hash": GENESIS_HASH,
        "material_format": "prev_hash|action|actor|incident_id|payload|created_at_material；incident_id 为空时用空串；payload 用 payload_canonical",
        "hash_rule": "entry_hash = sha256(material UTF-8)；prev_hash 为链上前一条的 entry_hash（首条为 genesis_hash）",
        "state": {
            "id": 1,
            "entries": int(state.entries or 0) if state is not None else None,
            "last_hash": (state.last_hash or "") if state is not None else None,
            "last_id": int(state.last_id or 0) if state is not None else None,
            "updated_at": _replay_iso(state.updated_at) if state is not None else None,
            "missing": state is None,
        },
        "entries": [_audit_entry(row) for row in chain_rows],
    }
    audit_verify_payload = {
        "schema": "dutyflow.evidence.audit_verify/v1",
        "export_no": export_no,
        "incident_no": incident.incident_no,
        "valid": bool(valid),
        "entries": entries,
        "broken_at": broken_at,
        "reason": reason,
        "checked_at": checked_at,
        "checked_at_utc": format_utc(stamp),
        "checked_at_cst": format_cst(stamp),
        "scope": "整条审计链（全部 AuditLog 记录）逐条复算 + 链状态行核对",
        "chain_tip": chain_tip,
        "incident_entries": len(incident_rows),
        "algorithm": ALGORITHM,
    }

    files: Dict[str, str] = {
        "incident.json": _json_text(incident_payload),
        "timeline.json": _json_text(timeline_payload),
        "runs.json": _json_text(runs_payload),
        "audit_incident.json": _json_text(audit_incident_payload),
        "audit_chain.json": _json_text(audit_chain_payload),
        "audit_verify.json": _json_text(audit_verify_payload),
        "postmortem.md": postmortem_md,
    }

    manifest_files: List[Dict[str, Any]] = []
    for name, kind, description in FILE_DESCRIPTIONS:
        text = files[name]
        manifest_files.append(
            {
                "path": name,
                "kind": kind,
                "bytes": len(text.encode("utf-8")),
                "sha256": _sha256_text(text),
                "description": description,
            }
        )
    bundle_digest_input = "".join(item["path"] + "\0" + item["sha256"] + "\n" for item in manifest_files)
    bundle_sha256 = _sha256_text(bundle_digest_input)
    total_bytes = sum(item["bytes"] for item in manifest_files)

    manifest: Dict[str, Any] = {
        "schema": SCHEMA,
        "export_no": export_no,
        "generated_at": _now_iso(stamp),
        "generated_at_utc": format_utc(stamp),
        "generated_at_cst": format_cst(stamp),
        "generated_by": actor,
        "incident": {
            "id": incident.id,
            "incident_no": incident.incident_no,
            "title": incident.title,
            "service": incident.service or "",
            "severity": incident.severity or "",
            "status": incident.status or "",
            "created_at": _replay_iso(incident.created_at),
            "resolved_at": _replay_iso(incident.resolved_at),
        },
        "files": manifest_files,
        "file_count": len(manifest_files),
        "bundle_bytes": total_bytes,
        "bundle_sha256": bundle_sha256,
        "bundle_sha256_rule": "sha256(对 files 列表依次拼接 \"path\\0sha256\\n\"（path 升序见 files）；不含 manifest.json)",
        "manifest_sha256_rule": "sha256(manifest.json 的 UTF-8 字节)；manifest.json 即本对象的 canonical JSON（key 排序、无多余空格），自身不含 manifest_sha256",
        "audit": {
            "valid": bool(valid),
            "entries": entries,
            "broken_at": broken_at,
            "reason": reason,
            "checked_at": checked_at,
            "incident_entries": len(incident_rows),
            "chain_tip": chain_tip,
            "algorithm": ALGORITHM,
        },
        "audit_valid_at_export": bool(valid),
        "missing_fields": missing_fields,
        "missing_labels": missing_labels,
        "evidence": {
            "runs": len(replay.get("runs") or []),
            "timeline_items": len(replay.get("timeline") or []),
            "narrative_count": replay.get("narrative_count") or 0,
            "postmortem_markdown_bytes": len(postmortem_md.encode("utf-8")),
        },
        "notes": [
            "证据包内容来自 DutyFlow 数据库记录；回放是记录重放，不是重新执行。",
            "审计链校验在导出时点重新执行；若 valid=false，请以 audit_verify.json 的 broken_at 为排查起点。",
            "人工复盘字段未填写时在 postmortem.md 中标注「待补充」，系统不编造。",
            "zip 内另含 manifest.json；其余文件与 manifest.files 一一对应。",
        ],
    }
    manifest_json = canonical_json(manifest)
    manifest_sha256 = _sha256_text(manifest_json)

    # 2) 落导出记录；导出动作写审计（若链状态行缺失则跳过并标注，不阻断取证）。
    audit_payload = {
        "export_no": export_no,
        "incident_no": incident.incident_no,
        "format": fmt,
        "file_count": len(manifest_files),
        "bundle_bytes": total_bytes,
        "bundle_sha256": bundle_sha256,
        "manifest_sha256": manifest_sha256,
        "audit_valid_at_export": bool(valid),
        "audit_entries_at_export": entries,
        "broken_at": broken_at,
        "missing_fields": missing_fields,
        "ip": ip or "",
    }
    audit_append_skipped = False
    try:
        append_audit(
            db,
            action="evidence.exported",
            actor=actor,
            incident_id=incident.id,
            payload=audit_payload,
        )
    except AuditChainIntegrityError:
        audit_append_skipped = True
    row = EvidenceExport(
        export_no=export_no,
        incident_id=incident.id,
        incident_no=incident.incident_no,
        generated_by=actor,
        generated_at=stamp,
        format=fmt,
        file_count=len(manifest_files),
        bundle_bytes=total_bytes,
        bundle_sha256=bundle_sha256,
        manifest_sha256=manifest_sha256,
        manifest_json=manifest,
        audit_valid=bool(valid),
        audit_entries=entries,
        audit_broken_at=broken_at,
        audit_checked_at=stamp,
        audit_append_skipped=audit_append_skipped,
        missing_fields_json=missing_fields,
    )
    db.add(row)
    db.commit()

    bundle: Dict[str, Any] = {
        "schema": SCHEMA,
        "export_no": export_no,
        "format": fmt,
        "incident_id": incident.id,
        "incident_no": incident.incident_no,
        "generated_at": _now_iso(stamp),
        "generated_at_utc": format_utc(stamp),
        "generated_at_cst": format_cst(stamp),
        "generated_by": actor,
        "files": files,
        "file_count": len(manifest_files),
        "manifest": manifest,
        "manifest_json": manifest_json,
        "manifest_sha256": manifest_sha256,
        "bundle_sha256": bundle_sha256,
        "bundle_bytes": total_bytes,
        "audit": manifest["audit"],
        "missing_fields": missing_fields,
        "missing_labels": missing_labels,
        "audit_append_skipped": audit_append_skipped,
        "zip_bytes": None,
    }
    if fmt == "zip":
        bundle["zip_bytes"] = build_zip(bundle)
    return bundle


def build_zip(bundle: Dict[str, Any]) -> bytes:
    """把证据包打成 ZIP：7 个内容文件 + manifest.json（内容与 manifest_sha256 对应）。"""
    stamp = bundle.get("generated_at") or ""
    try:
        parsed = datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        parsed = utcnow()
    date_time = (parsed.year, parsed.month, parsed.day, parsed.hour, parsed.minute, parsed.second)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        entries: List[tuple] = [(name, text) for name, text in bundle["files"].items()]
        entries.append(("manifest.json", bundle["manifest_json"]))
        for name, text in entries:
            info = zipfile.ZipInfo(name, date_time=date_time)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, text.encode("utf-8"))
    return buffer.getvalue()


def export_to_dict(row: EvidenceExport) -> Dict[str, Any]:
    return {
        "export_no": row.export_no,
        "incident_id": row.incident_id,
        "incident_no": row.incident_no,
        "generated_by": row.generated_by or "",
        "generated_at": _replay_iso(row.generated_at),
        "generated_at_utc": format_utc(row.generated_at),
        "generated_at_cst": format_cst(row.generated_at),
        "format": row.format or "json",
        "file_count": row.file_count or 0,
        "bundle_bytes": row.bundle_bytes or 0,
        "bundle_sha256": row.bundle_sha256 or "",
        "manifest_sha256": row.manifest_sha256 or "",
        "audit_valid": bool(row.audit_valid),
        "audit_broken_at": row.audit_broken_at,
        "audit_append_skipped": bool(row.audit_append_skipped),
        "missing_fields": row.missing_fields_json or [],
    }


def list_exports(db: Session, incident_id: int, limit: int = 10) -> List[Dict[str, Any]]:
    rows = (
        db.execute(
            select(EvidenceExport)
            .where(EvidenceExport.incident_id == incident_id)
            .order_by(EvidenceExport.generated_at.desc(), EvidenceExport.id.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    return [export_to_dict(row) for row in rows]

