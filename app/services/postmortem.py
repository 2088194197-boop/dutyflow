"""M5 事故复盘：人工字段存储、缺失项判定与 Markdown 渲染。

设计约束：
- 自动部分只写记录里可证实的事实（事件、审批、执行、审计）；
- 人工字段（影响补充/根因/处置复盘/改进项/负责人）未填写时显式标「待补充」，绝不编造；
- 保存复盘会写 `postmortem.updated` 审计记录，和事故/计划/导出共用同一条哈希链。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..audit import append_audit
from ..models import Incident, IncidentPostmortem
from ..timeutil import format_cst, format_utc, to_naive_utc, utcnow

TEXT_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("impact_note", "影响补充"),
    ("root_cause", "根因分析"),
    ("response_review", "处置复盘"),
    ("action_items", "改进项"),
)
OWNER_FIELD = ("owner", "复盘负责人")
ALL_FIELDS: Tuple[Tuple[str, str], ...] = TEXT_FIELDS + (OWNER_FIELD,)
FIELD_LABELS: Dict[str, str] = dict(ALL_FIELDS)
TEXT_LABELS: Dict[str, str] = dict(TEXT_FIELDS)
MAX_TEXT_LEN = 4000
MAX_OWNER_LEN = 64
MISSING_MARK = "待补充"


class PostmortemError(Exception):
    """复盘字段不合法或事故不存在。"""

    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return to_naive_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_text(value: Any, *, label: str, max_len: int = MAX_TEXT_LEN) -> Optional[str]:
    """清洗人工文本：去首尾空白；空串视为未填写（None）；超长拒绝。"""
    if value is None:
        return None
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return None
    if len(text) > max_len:
        raise PostmortemError(
            "postmortem_too_long", f"{label}最多 {max_len} 个字符（当前 {len(text)} 个）。", 422
        )
    return text


def get_postmortem(db: Session, incident_id: int) -> Optional[IncidentPostmortem]:
    return (
        db.execute(
            select(IncidentPostmortem).where(IncidentPostmortem.incident_id == incident_id)
        )
        .scalars()
        .first()
    )


def postmortem_to_dict(pm: Optional[IncidentPostmortem]) -> Dict[str, Any]:
    """空复盘返回全空字段，模板/API 无需判空。"""
    if pm is None:
        return {
            "incident_id": None,
            "impact_note": "",
            "root_cause": "",
            "response_review": "",
            "action_items": "",
            "owner": "",
            "created_by": "",
            "created_at": None,
            "created_at_utc": None,
            "created_at_cst": None,
            "updated_by": "",
            "updated_at": None,
            "updated_at_utc": None,
            "updated_at_cst": None,
            "has_record": False,
        }
    return {
        "incident_id": pm.incident_id,
        "impact_note": pm.impact_note or "",
        "root_cause": pm.root_cause or "",
        "response_review": pm.response_review or "",
        "action_items": pm.action_items or "",
        "owner": pm.owner or "",
        "created_by": pm.created_by or "",
        "created_at": _iso(pm.created_at),
        "created_at_utc": format_utc(pm.created_at),
        "created_at_cst": format_cst(pm.created_at),
        "updated_by": pm.updated_by or "",
        "updated_at": _iso(pm.updated_at),
        "updated_at_utc": format_utc(pm.updated_at),
        "updated_at_cst": format_cst(pm.updated_at),
        "has_record": True,
    }


def missing_fields(data: Dict[str, Any]) -> List[str]:
    """按固定顺序返回仍未填写（空/仅空白）的字段 key。"""
    result: List[str] = []
    for key, _label in ALL_FIELDS:
        value = data.get(key)
        if not value or not str(value).strip():
            result.append(key)
    return result


def missing_labels(data: Dict[str, Any]) -> List[str]:
    return [FIELD_LABELS[key] for key in missing_fields(data)]


def upsert_postmortem(
    db: Session,
    incident_id: int,
    *,
    values: Dict[str, Any],
    actor: str,
    ip: str = "",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """保存复盘人工字段。values 只包含本次要写入的 key（空串表示清空）。

    返回 {postmortem, missing_fields, missing_labels, changed_fields, created}。
    无实际变化时不写库、不写审计（重复点击保存是幂等的）。
    """
    incident = db.get(Incident, incident_id)
    if incident is None:
        raise PostmortemError("incident_not_found", "事故不存在。", 404)
    cleaned: Dict[str, Optional[str]] = {}
    for key, value in values.items():
        if key in TEXT_LABELS:
            cleaned[key] = _clean_text(value, label=TEXT_LABELS[key])
        elif key == "owner":
            cleaned[key] = _clean_text(value, label=OWNER_FIELD[1], max_len=MAX_OWNER_LEN)

    stamp = to_naive_utc(now) or utcnow()
    pm = get_postmortem(db, incident_id)
    existing = postmortem_to_dict(pm)
    changed: List[str] = []
    for key, value in cleaned.items():
        if (existing.get(key) or "") != (value or ""):
            changed.append(key)
    if not cleaned or not changed:
        return {
            "postmortem": existing,
            "missing_fields": missing_fields(existing),
            "missing_labels": missing_labels(existing),
            "changed_fields": [],
            "created": False,
        }

    created = pm is None
    if pm is None:
        pm = IncidentPostmortem(
            incident_id=incident_id,
            created_by=actor[:64],
            created_at=stamp,
            updated_by=actor[:64],
            updated_at=stamp,
        )
        db.add(pm)
    for key, value in cleaned.items():
        setattr(pm, key, value)
    pm.updated_by = actor[:64]
    pm.updated_at = stamp
    db.flush()
    data = postmortem_to_dict(pm)
    labels_missing = missing_labels(data)
    append_audit(
        db,
        action="postmortem.updated",
        actor=actor[:64],
        incident_id=incident_id,
        payload={
            "incident_no": incident.incident_no,
            "created": created,
            "updated_fields": changed,
            "updated_labels": [FIELD_LABELS.get(key, key) for key in changed],
            "missing_fields": missing_fields(data),
            "missing_labels": labels_missing,
            "owner": data.get("owner") or None,
            "ip": ip or "",
        },
    )
    db.commit()
    return {
        "postmortem": data,
        "missing_fields": missing_fields(data),
        "missing_labels": labels_missing,
        "changed_fields": changed,
        "created": created,
    }


# --------------------------------------------------------------------------- markdown


def _md_cell(value: Any) -> str:
    """表格单元格转义：竖线、换行与空值。"""
    if value is None:
        return MISSING_MARK
    text = str(value).strip()
    if not text:
        return MISSING_MARK
    return text.replace("|", "\\|").replace("\r\n", "<br>").replace("\n", "<br>")


def _md_escape_line(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\r\n", "\n").replace("\r", "\n").strip()


def _human_block(label: str, value: Any) -> List[str]:
    """人工段落：已填则原样输出；未填显式标「待补充」，不编造。"""
    text = _md_escape_line(value)
    if text:
        return [text, ""]
    return [f"> {MISSING_MARK}：{label}尚未填写，由复盘负责人补充；系统不编造。", ""]


def _incident_facts(incident: Incident, replay: Dict[str, Any]) -> List[str]:
    summary = replay.get("incident") or {}
    lines: List[str] = []
    service = incident.service or "未记录"
    lines.append(f"- 服务：`{service}`")
    lines.append(
        f"- 事故级别：{summary.get('severity_label') or incident.severity}（{incident.severity}）；"
        f"状态：{summary.get('status_label') or incident.status}（{incident.status}）"
    )
    alerts = summary.get("alerts") or []
    if alerts:
        names = "、".join(f"`{item.get('alertname')}`" for item in alerts if item.get("alertname"))
        lines.append(f"- 告警：共 {len(alerts)} 条" + (f"（{names}）" if names else ""))
    else:
        lines.append("- 告警：记录中无关联告警")
    lines.append(f"- 发生时间：{summary.get('created_at_utc')} UTC / {summary.get('created_at_cst')} CST")
    if summary.get("acknowledged_at_utc"):
        lines.append(
            f"- 首次响应：{summary.get('acknowledged_at_utc')} UTC / {summary.get('acknowledged_at_cst')} CST"
        )
    else:
        lines.append("- 首次响应：尚未确认接手")
    if summary.get("resolved_at_utc"):
        lines.append(
            f"- 恢复时间：{summary.get('resolved_at_utc')} UTC / {summary.get('resolved_at_cst')} CST；"
            f"全程 {summary.get('duration_label') or '—'}"
        )
    else:
        lines.append(f"- 恢复时间：尚未闭环；截至生成时已持续 {summary.get('duration_label') or '—'}")
    lines.append(
        f"- 记录规模：事件 {summary.get('counts', {}).get('events', 0)} 条、处置计划 "
        f"{summary.get('counts', {}).get('runs', 0)} 份、审计记录 {summary.get('counts', {}).get('audit', 0)} 条"
    )
    lines.append("")
    return lines


def _timeline_rows(replay: Dict[str, Any]) -> List[str]:
    rows: List[str] = []
    for index, item in enumerate(replay.get("timeline") or [], start=1):
        if item.get("layer") == "audit":
            continue
        rows.append(
            "| {idx} | {utc} | {cst} | {layer} | {title} | {detail} | {actor} |".format(
                idx=index,
                utc=_md_cell(item.get("at_utc")),
                cst=_md_cell(item.get("at_cst")),
                layer=_md_cell(item.get("layer_label")),
                title=_md_cell(item.get("title")),
                detail=_md_cell(item.get("detail")),
                actor=_md_cell(item.get("actor")),
            )
        )
    return rows


def _run_rows(replay: Dict[str, Any]) -> List[str]:
    rows: List[str] = []
    for run in replay.get("runs") or []:
        approvals = run.get("approvals") or []
        vote_bits = []
        for vote in approvals:
            vote_bits.append(f"{vote.get('approver')} {vote.get('decision_label')}")
        approval_text = "；".join(vote_bits) if vote_bits else "未投票"
        exec_bits: List[str] = []
        if run.get("execution_started_at"):
            exec_bits.append(f"开始 {run.get('execution_started_at')}")
        if run.get("execution_finished_at"):
            exec_bits.append(f"结束 {run.get('execution_finished_at')}")
        if run.get("executed_by"):
            exec_bits.append(f"执行者 {run.get('executed_by')}")
        exec_text = "；".join(exec_bits) if exec_bits else "未执行"
        verify_bits: List[str] = []
        if run.get("verification_passed") is True:
            verify_bits.append("验证通过")
        elif run.get("verification_passed") is False:
            verify_bits.append("验证未通过")
        if run.get("rolled_back_at"):
            verify_bits.append(f"自动回滚 {run.get('rolled_back_at')}")
        if run.get("rollback_reason"):
            verify_bits.append(run.get("rollback_reason"))
        if run.get("execution_error"):
            verify_bits.append(run.get("execution_error"))
        verify_text = "；".join(verify_bits) if verify_bits else "尚未验证"
        rows.append(
            "| {run_no} | {title} | {status} | {risk} | {requester} | {approval} | {execution} | {verify} |".format(
                run_no=_md_cell(run.get("run_no")),
                title=_md_cell(run.get("runbook_title")),
                status=_md_cell(run.get("status_label")),
                risk=_md_cell(run.get("risk_label")),
                requester=_md_cell(run.get("created_by")),
                approval=_md_cell(approval_text),
                execution=_md_cell(exec_text),
                verify=_md_cell(verify_text),
            )
        )
    return rows


def _run_step_sections(replay: Dict[str, Any]) -> List[str]:
    lines: List[str] = []
    for run in replay.get("runs") or []:
        steps = run.get("steps") or []
        if not steps:
            continue
        lines.append(
            f"### {run.get('run_no')} · {run.get('runbook_title')}（{run.get('status_label')}）"
        )
        lines.append("")
        lines.append("| 阶段 | 步骤 | 动作 | 结果 | 耗时 | 目标 / 说明 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        sample_lines: List[str] = []
        for step in steps:
            detail_parts: List[str] = []
            if step.get("target"):
                detail_parts.append(str(step.get("target")))
            if step.get("error"):
                detail_parts.append(f"错误：{step.get('error')}")
            if step.get("status") == "skipped" and not step.get("error"):
                detail_parts.append("未触发 / 前置步骤失败，未执行")
            result = step.get("result") or {}
            if isinstance(result, dict):
                if result.get("status") is not None:
                    detail_parts.append(
                        f"HTTP {result.get('status')}（期望 {result.get('expect_status', '—')}）"
                    )
                if result.get("duration_ms") is not None:
                    detail_parts.append(f"耗时 {result.get('duration_ms')}ms")
            duration = step.get("duration_ms")
            lines.append(
                "| {phase} | {title} | {action} | {status} | {duration} | {detail} |".format(
                    phase=_md_cell(step.get("phase_label")),
                    title=_md_cell(step.get("title")),
                    action=_md_cell(step.get("action_label")),
                    status=_md_cell(step.get("status_label")),
                    duration=(f"{duration}ms" if duration is not None else "—"),
                    detail=_md_cell("；".join(detail_parts)),
                )
            )
            samples = result.get("samples") if isinstance(result, dict) else None
            if isinstance(samples, list) and samples:
                sample_bits = []
                for sample in samples:
                    attempt = sample.get("attempt", "?")
                    sample_status = sample.get("status")
                    sample_ms = sample.get("duration_ms")
                    sample_ok = "通过" if sample.get("ok") else "失败"
                    err = sample.get("error")
                    bit = f"#{attempt} HTTP {sample_status if sample_status is not None else '—'} / {sample_ms if sample_ms is not None else '—'}ms / {sample_ok}"
                    if err:
                        bit += f"（{err}）"
                    sample_bits.append(bit)
                sample_lines.append(
                    f"- {_md_escape_line(step.get('title') or step.get('step_id') or '步骤')}："
                    + "；".join(sample_bits)
                )
        if sample_lines:
            lines.append("")
            lines.append("**验证样本：** 按执行步骤列出每次 HTTP 尝试（最多 5 条/步）；完整样本见 `runs.json`。")
            lines.append("")
            lines.extend(sample_lines)
        lines.append("")
    return lines


def _exports_rows(replay: Dict[str, Any]) -> List[str]:
    rows: List[str] = []
    for item in replay.get("exports") or []:
        rows.append(
            "| {export_no} | {gen_utc} | {gen_cst} | {fmt} | {files} | {valid} | {bundle} |".format(
                export_no=_md_cell(item.get("export_no")),
                gen_utc=_md_cell(item.get("generated_at_utc")),
                gen_cst=_md_cell(item.get("generated_at_cst")),
                fmt=_md_cell(item.get("format")),
                files=_md_cell(item.get("file_count")),
                valid=("有效" if item.get("audit_valid") else "无效" + (f"（broken_at #{item.get('audit_broken_at')}）" if item.get("audit_broken_at") else "")),
                bundle=_md_cell((item.get("bundle_sha256") or "")[:16] + "…" if item.get("bundle_sha256") else "—"),
            )
        )
    return rows


def render_postmortem_markdown(
    db: Session,
    incident: Incident,
    replay: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> str:
    """根据记录与人工字段渲染复盘 Markdown；缺项显式标「待补充」。"""
    stamp = to_naive_utc(now) or utcnow()
    data = postmortem_to_dict(get_postmortem(db, incident.id))
    if not data.get("has_record"):
        data.update(replay.get("postmortem") or {})
    missing = missing_labels(data)
    audit = replay.get("audit") or {}
    summary = replay.get("incident") or {}
    lines: List[str] = []
    lines.append(f"# 事故复盘 · {incident.incident_no}")
    lines.append("")
    lines.append(f"> 自动生成时间：{format_utc(stamp)} UTC / {format_cst(stamp)} CST（北京时间）· 生成器：DutyFlow M5")
    lines.append("> 说明：本复盘由 DutyFlow 根据已落库的事件、审批、执行与审计记录自动生成；人工字段未填写时显式标注「待补充」，系统不编造。回放是记录重放，不是重新执行。")
    lines.append("")
    lines.append(f"- 事故编号：`{incident.incident_no}`")
    lines.append(f"- 标题：{incident.title}")
    lines.append(f"- 复盘负责人：{data.get('owner') or MISSING_MARK}")
    if data.get("updated_at_utc"):
        lines.append(
            f"- 复盘最近保存：{data.get('updated_at_utc')} UTC / {data.get('updated_at_cst')} CST · {data.get('updated_by') or '—'}"
        )
    else:
        lines.append("- 复盘最近保存：尚未保存（以下人工字段均按未填写处理）")
    lines.append(f"- 审计链：{'完整' if audit.get('valid') else '异常'}（共 {audit.get('entries', 0)} 条；本事故关联 {audit.get('incident_entries', 0)} 条）")
    lines.append("")
    lines.append("## 1. 摘要")
    lines.append("")
    lines.append(f"- {incident.title}")
    if incident.summary:
        lines.append(f"- 告警摘要：{_md_escape_line(incident.summary)}")
    lines.append(
        f"- 当前状态：{summary.get('status_label') or incident.status}；级别：{summary.get('severity_label') or incident.severity}；"
        f"全程 {summary.get('duration_label') or '—'}"
    )
    lines.append(
        f"- 处置概况：共 {summary.get('counts', {}).get('runs', 0)} 份处置计划、"
        f"{summary.get('counts', {}).get('steps', 0)} 条执行步骤记录；完整证据包可经 `GET /api/v1/incidents/{incident.id}/evidence` 导出。"
    )
    lines.append("")
    lines.append("## 2. 影响范围")
    lines.append("")
    lines.append("### 2.1 记录可证实的事实")
    lines.append("")
    lines.extend(_incident_facts(incident, replay))
    lines.append("### 2.2 影响补充（人工）")
    lines.append("")
    lines.extend(_human_block("影响补充", data.get("impact_note")))
    lines.append("## 3. 时间线")
    lines.append("")
    lines.append("> 下表为叙事时间线（事件 / 审批 / 执行 / 治理层），每步同时给出 UTC 与北京时间（CST，UTC+8）。审计层逐条记录见证据包 `audit_incident.json`。")
    lines.append("")
    timeline_rows = _timeline_rows(replay)
    if timeline_rows:
        lines.append("| # | UTC | 北京时间（CST） | 层 | 事件 | 说明 | 操作者 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        lines.extend(timeline_rows)
    else:
        lines.append("> 记录中尚无时间线条目。")
    lines.append("")
    lines.append("## 4. 根因分析")
    lines.append("")
    lines.extend(_human_block("根因分析", data.get("root_cause")))
    lines.append("## 5. 处置动作与验证")
    lines.append("")
    lines.append("### 5.1 处置复盘（人工）")
    lines.append("")
    lines.extend(_human_block("处置复盘", data.get("response_review")))
    lines.append("### 5.2 处置计划与审批（自动）")
    lines.append("")
    run_rows = _run_rows(replay)
    if run_rows:
        lines.append("| 计划编号 | 预案 | 状态 | 风险 | 发起人 | 审批 | 执行 | 验证与回滚 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        lines.extend(run_rows)
    else:
        lines.append("> 本事故未生成处置计划。")
    lines.append("")
    step_sections = _run_step_sections(replay)
    if step_sections:
        lines.append("### 5.3 执行步骤与验证样本（自动）")
        lines.append("")
        lines.extend(step_sections)
    lines.append("## 6. 审计与证据")
    lines.append("")
    if audit.get("valid"):
        lines.append(
            f"- 审计链校验：**有效**（整链 {audit.get('entries', 0)} 条全部复算通过；本事故关联 {audit.get('incident_entries', 0)} 条）"
        )
    else:
        lines.append(
            f"- 审计链校验：**无效**（整链 {audit.get('entries', 0)} 条；异常位置 `broken_at=#{audit.get('broken_at')}`；原因：{audit.get('reason') or '未知'}）"
        )
    chain_tip = audit.get("chain_tip") or {}
    if chain_tip.get("entry_hash"):
        lines.append(
            f"- 链尾：记录 #{chain_tip.get('id')} · `{chain_tip.get('entry_hash')[:16]}…` · {chain_tip.get('created_at_utc')} UTC / {chain_tip.get('created_at_cst')} CST"
        )
    lines.append(
        "- 完整性说明：每次导出证据包都会重新校验整条审计链，校验结果（`audit_valid_at_export`、`broken_at`）与各文件 SHA-256 写入 `manifest.json`，导出动作本身再写入审计链（`evidence.exported`）。"
    )
    lines.append("")
    exports_rows = _exports_rows(replay)
    if exports_rows:
        lines.append("| 导出编号 | 生成时间（UTC） | 生成时间（CST） | 格式 | 文件数 | 当时审计链 | 证据包 SHA-256 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        lines.extend(exports_rows)
    else:
        lines.append("> 尚无证据包导出记录；导出后此处会列出编号、时点校验结果与摘要哈希。")
    lines.append("")
    lines.append("## 7. 改进项")
    lines.append("")
    lines.extend(_human_block("改进项", data.get("action_items")))
    lines.append("## 8. 缺失项")
    lines.append("")
    if missing:
        lines.append("以下人工字段尚未填写，已在上文对应位置标注「待补充」：")
        lines.append("")
        for label in missing:
            lines.append(f"- {label}")
    else:
        lines.append("无：复盘人工字段已填写完整。")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(
        f"本文件由 DutyFlow 自动生成；回放与证据包入口：`/incidents/{incident.id}/replay`、`/api/v1/incidents/{incident.id}/evidence`。"
    )
    lines.append("")
    return "\n".join(lines)


def build_postmortem_view(db: Session, incident_id: int) -> Optional[Dict[str, Any]]:
    """供页面/API 复用：当前复盘字段 + 缺失项。事故不存在返回 None。"""
    incident = db.get(Incident, incident_id)
    if incident is None:
        return None
    data = postmortem_to_dict(get_postmortem(db, incident_id))
    data["missing_fields"] = missing_fields(data)
    data["missing_labels"] = missing_labels(data)
    return data
