"""M5 回放、复盘与证据包 API。

读接口：`GET /replay`、`GET /postmortem.md`；写接口：`PUT /postmortem`（值班员/管理员）；
`GET /evidence` 会在导出时点重新校验审计链并写入导出记录 + `evidence.exported` 审计（GET 有副作用，属有意设计）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Incident
from ..services.evidence import build_evidence_bundle
from ..services.postmortem import (
    PostmortemError,
    missing_fields,
    missing_labels,
    postmortem_to_dict,
    render_postmortem_markdown,
    upsert_postmortem,
)
from ..services.replay import build_replay
from ..services.runbook_workflow import expire_stale_runs
from ..services.users import ROLE_ADMIN, ROLE_REQUESTER
from ..webmeta import actor_for, client_ip, require_role

router = APIRouter(prefix="/api/v1/incidents", tags=["replay"])


class PostmortemBody(BaseModel):
    """复盘人工字段（均可选；未出现的字段保持原值，空串表示清空）。"""

    model_config = ConfigDict(extra="forbid")
    impact_note: Optional[str] = Field(default=None, max_length=4000)
    root_cause: Optional[str] = Field(default=None, max_length=4000)
    response_review: Optional[str] = Field(default=None, max_length=4000)
    action_items: Optional[str] = Field(default=None, max_length=4000)
    owner: Optional[str] = Field(default=None, max_length=64)


def _get_incident(db: Session, incident_id: int) -> Incident:
    incident = db.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="incident not found")
    return incident


@router.get("/{incident_id}/replay")
def get_incident_replay(incident_id: int, db: Session = Depends(get_db)) -> Dict[str, Any]:
    """事故回放数据：分层时间线（UTC + 北京时间）、计划、审计校验、复盘与导出记录。只读。"""
    incident = _get_incident(db, incident_id)
    expire_stale_runs(db)
    return build_replay(db, incident)


@router.get("/{incident_id}/postmortem.md")
def get_incident_postmortem_markdown(
    incident_id: int,
    download: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> PlainTextResponse:
    """复盘 Markdown：自动事实 + 人工字段；缺项显式标「待补充」。"""
    incident = _get_incident(db, incident_id)
    expire_stale_runs(db)
    replay = build_replay(db, incident)
    markdown = render_postmortem_markdown(db, incident, replay)
    headers: Dict[str, str] = {}
    if download:
        filename = "dutyflow-postmortem-" + incident.incident_no + ".md"
        headers["Content-Disposition"] = "attachment; filename=\"" + filename + "\""
    return PlainTextResponse(markdown, media_type="text/markdown", headers=headers)


@router.put("/{incident_id}/postmortem")
def put_incident_postmortem(
    request: Request,
    incident_id: int,
    payload: PostmortemBody,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """保存复盘人工字段（值班员 / 管理员）；写审计 postmortem.updated。"""
    require_role(request, ROLE_REQUESTER, ROLE_ADMIN)
    incident = _get_incident(db, incident_id)
    values = payload.model_dump(exclude_unset=True)
    try:
        result = upsert_postmortem(
            db,
            incident.id,
            values=values,
            actor=actor_for(request),
            ip=client_ip(request),
        )
    except PostmortemError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    result["incident_id"] = incident.id
    result["incident_no"] = incident.incident_no
    result["markdown_path"] = "/api/v1/incidents/" + str(incident.id) + "/postmortem.md"
    return result


@router.get("/{incident_id}/evidence")
def get_incident_evidence(
    request: Request,
    incident_id: int,
    format: str = Query(default="json"),
    download: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> Response:
    """导出证据包（json / zip）。导出时重新校验审计链，并写入导出记录与 evidence.exported 审计。"""
    fmt = (format or "json").strip().lower()
    if fmt not in ("json", "zip"):
        raise HTTPException(status_code=422, detail="format 仅支持 json 或 zip")
    incident = _get_incident(db, incident_id)
    expire_stale_runs(db)
    bundle = build_evidence_bundle(
        db,
        incident,
        actor=actor_for(request),
        ip=client_ip(request),
        fmt=fmt,
    )
    export_no = bundle["export_no"]
    base = "dutyflow-evidence-" + incident.incident_no + "-" + export_no
    if fmt == "zip":
        headers = {"Content-Disposition": "attachment; filename=\"" + base + ".zip\""}
        return Response(
            content=bundle["zip_bytes"],
            media_type="application/zip",
            headers=headers,
        )
    body: Dict[str, Any] = {
        "schema": "dutyflow.evidence.response/v1",
        "export_no": export_no,
        "incident_id": bundle["incident_id"],
        "incident_no": bundle["incident_no"],
        "format": fmt,
        "generated_at": bundle["generated_at"],
        "generated_at_utc": bundle["generated_at_utc"],
        "generated_at_cst": bundle["generated_at_cst"],
        "generated_by": bundle["generated_by"],
        "audit": bundle["audit"],
        "audit_append_skipped": bundle["audit_append_skipped"],
        "missing_fields": bundle["missing_fields"],
        "missing_labels": bundle["missing_labels"],
        "file_count": bundle["file_count"],
        "bundle_bytes": bundle["bundle_bytes"],
        "bundle_sha256": bundle["bundle_sha256"],
        "manifest_sha256": bundle["manifest_sha256"],
        "manifest": bundle["manifest"],
        "manifest_json": bundle["manifest_json"],
        "files": bundle["files"],
    }
    headers = {}
    if download:
        headers["Content-Disposition"] = "attachment; filename=\"" + base + ".json\""
    return JSONResponse(content=body, headers=headers)

