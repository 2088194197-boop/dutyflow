"""M5：事故回放、人工复盘与证据包导出。"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import datetime, timedelta
from typing import Any, Dict, List

from sqlalchemy import select

from app.audit import canonical_json, verify_audit_chain
from app.db import SessionLocal
from app.models import AuditChainState, AuditLog, EvidenceExport
from test_m4_engine import (
    audit_actions,
    audit_payloads,
    create_incident,
    fake_executors,
    get_run,
    login_as,
    make_run,
    ok_handler,
    override_today,
    process_queue,
    seed_demo_users,
    slow_quote_handler,
)

LAYER_ORDER = {"event": 0, "approval": 1, "execution": 2, "governance": 3, "audit": 4}
PM_FULL = {
    "impact_note": "行情查询接口 P99 延迟在 800ms 阈值上方持续约 15 秒，期间 /quote 请求成功但耗时明显上升，未出现错误响应。",
    "root_cause": "演示服务 market-query-svc 新版本 v2-bad 将默认延迟注入为 1500ms，叠加合成行情查询耗时后超过 P99 告警阈值。",
    "response_review": "Alertmanager 告警自动建档后，值班员确认接手；按 rollback-market-query 预案完成 dry-run 与双人四眼审批后由执行器回滚并验证通过。",
    "action_items": "1) 发布流水线增加 P99 延迟基线门禁；2) 新版本发布后自动执行 60 秒金丝雀观察；3) 将延迟注入开关纳入变更审批清单。",
    "owner": "oncall",
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _success_run(client) -> tuple:
    """造一条完整成功链路：事故 → 计划 → 四眼审批 → 执行 → 验证通过。客户端留在 oncall。"""
    seed_demo_users()
    override_today("force_open")
    incident_id, run_id = make_run(client)
    assert process_queue(fake_executors(ok_handler)) == 1
    assert get_run(run_id).status == "succeeded"
    return incident_id, run_id


def _incident_no(client, incident_id: int) -> str:
    resp = client.get(f"/api/v1/incidents/{incident_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()["incident_no"]


def _parse_utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")


def _by_layer(data: Dict[str, Any]) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {key: [] for key in LAYER_ORDER}
    for item in data["timeline"]:
        out[item["layer"]].append(item)
    return out


def _export_count() -> int:
    with SessionLocal() as db:
        return len(db.execute(select(EvidenceExport)).scalars().all())


def _chain_entries() -> int:
    with SessionLocal() as db:
        valid, entries, broken_at, reason = verify_audit_chain(db)
        assert broken_at is None, reason
        return entries


# --------------------------------------------------------------------------- 1. auth / 404


def test_m5_pages_and_apis_require_login_and_report_404(client):
    for path in ("/replay", "/incidents/1/replay"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/login")
    for path in (
        "/api/v1/incidents/1/replay",
        "/api/v1/incidents/1/postmortem.md",
        "/api/v1/incidents/1/evidence",
    ):
        assert client.get(path).status_code == 401
    assert client.put("/api/v1/incidents/1/postmortem", json={"root_cause": "x"}).status_code == 401
    form = client.post("/incidents/1/postmortem", data={"root_cause": "x"}, follow_redirects=False)
    assert form.status_code == 303 and form.headers["location"].startswith("/login")

    login_as(client, "opsadmin")
    assert client.get("/incidents/999/replay").status_code == 404
    assert client.get("/api/v1/incidents/999/replay").status_code == 404
    assert client.get("/api/v1/incidents/999/postmortem.md").status_code == 404
    assert client.put("/api/v1/incidents/999/postmortem", json={"root_cause": "x"}).status_code == 404
    assert client.get("/api/v1/incidents/999/evidence").status_code == 404
    post = client.post("/incidents/999/postmortem", data={"root_cause": "x"}, follow_redirects=False)
    assert post.status_code == 404


# --------------------------------------------------------------------------- 2. replay


def test_replay_layers_dual_timezone_and_readonly(client):
    incident_id, run_id = _success_run(client)
    incident_no = _incident_no(client, incident_id)
    before_actions = audit_actions(incident_id)
    entries_before = _chain_entries()

    api = client.get(f"/api/v1/incidents/{incident_id}/replay")
    assert api.status_code == 200, api.text
    data = api.json()
    assert data["disclaimer"]
    assert data["incident"]["incident_no"] == incident_no
    counts = data["incident"]["counts"]
    assert counts["runs"] == 1 and counts["steps"] == 6 and counts["approvals"] == 2
    assert counts["audit"] == len(before_actions) == 8

    layers = {layer["key"]: layer for layer in data["layers"]}
    assert list(layers) == ["all", "event", "approval", "execution", "governance", "audit"]
    by_layer = _by_layer(data)
    narrative = sum(len(by_layer[key]) for key in ("event", "approval", "execution", "governance"))
    assert data["narrative_count"] == narrative == layers["all"]["count"]
    for key in LAYER_ORDER:
        assert layers[key]["count"] == len(by_layer[key])
    assert len(by_layer["event"]) == 2
    assert len(by_layer["approval"]) == 5
    assert len(by_layer["execution"]) == 9
    assert len(by_layer["audit"]) == counts["audit"]

    # 排序：时间升序；同一秒内按事件 → 审批 → 执行 → 治理 → 审计。
    order = [(_parse_utc(item["at_utc"]), LAYER_ORDER[item["layer"]]) for item in data["timeline"]]
    assert order == sorted(order)
    # 双时区：每条同时给出 UTC 与北京时间（CST = UTC + 8h）。
    for item in data["timeline"]:
        assert _parse_utc(item["at_cst"]) - _parse_utc(item["at_utc"]) == timedelta(hours=8)
        assert item["at_utc"] and item["at"]

    assert [item["title"] for item in by_layer["event"]] == ["事故建档", "收到告警"]
    approval_titles = [item["title"] for item in by_layer["approval"]]
    assert approval_titles == ["生成处置计划", "提交四眼审批", "审批通过", "审批通过", "四眼审批通过"]
    assert any("user:approver1" in item["actor"] for item in by_layer["approval"])
    assert any("user:approver2" in item["actor"] for item in by_layer["approval"])

    exec_items = by_layer["execution"]
    step_items = [item for item in exec_items if item["step"] is not None]
    assert len(step_items) == 6
    skipped = [item for item in step_items if item["step"]["status"] == "skipped"]
    assert len(skipped) == 1
    assert skipped[0]["step"]["error"] == "未触发回滚（执行与验证均通过）"
    assert "未触发回滚" in skipped[0]["detail"]
    # s3(回滚后 /healthz)、v1(/healthz) 与 v2(/quote) 带验证样本；v2 记录 120ms 实测值。
    sample_items = [item for item in exec_items if item["samples"]]
    assert len(sample_items) == 3
    assert [item["title"] for item in sample_items] == ["回滚后健康检查", "验证 /healthz 恢复", "验证 /quote 可查询"]
    v2 = sample_items[-1]
    assert v2["step"]["status"] == "succeeded"
    assert v2["samples"][0]["ok"] is True
    assert v2["samples"][0]["duration_ms"] == 120
    terminals = [item for item in exec_items if item["title"] == "执行完成并通过验证"]
    assert len(terminals) == 1 and terminals[0]["actor"] == "executor:dutyflow"
    assert not [item for item in exec_items if item["title"] in ("验证未通过，自动回滚止损", "执行失败，需人工介入")]

    assert len(data["runs"]) == 1
    run = data["runs"][0]
    assert run["run_no"] == get_run(run_id).run_no
    assert run["runbook_name"] == "rollback-market-query" and run["status"] == "succeeded"
    assert [step["step_id"] for step in run["steps"]] == ["s1", "s2", "s3", "v1", "v2", "r1"]
    assert run["steps"][-1]["status"] == "skipped"

    audit = data["audit"]
    assert audit["valid"] is True and audit["broken_at"] is None
    assert audit["entries"] == entries_before
    assert audit["incident_entries"] == counts["audit"]
    assert audit["chain_tip"] and audit["chain_tip"]["id"] == max(
        item["audit"]["id"] for item in by_layer["audit"]
    )
    assert data["postmortem"]["has_record"] is False
    assert data["postmortem"]["missing_fields"] == [
        "impact_note", "root_cause", "response_review", "action_items", "owner"
    ]
    assert data["exports"] == []

    # 回放页：只读、无自动刷新、全部条目服务端直出（无 JS 时全部可见），不写任何审计。
    page = client.get(f"/incidents/{incident_id}/replay")
    assert page.status_code == 200
    html = page.text
    assert "data-replay" in html and "data-replay-track" in html
    assert html.count("data-replay-item") == len(data["timeline"])
    assert "is-hidden" not in html
    assert "data-watch-url" not in html
    assert "只读回放" in html and "READ-ONLY REPLAY" in html
    assert "回放是记录重放，不是重新执行" in html
    assert "不会触发任何 K8s / Nginx 动作" in html
    assert "复盘记录" in html and "证据包与整链校验" in html
    assert f"/api/v1/incidents/{incident_id}/evidence" in html
    assert f"/api/v1/incidents/{incident_id}/postmortem.md" in html
    incident_page = client.get(f"/incidents/{incident_id}")
    assert incident_page.status_code == 200
    assert f"/incidents/{incident_id}/replay" in incident_page.text
    assert "回放与复盘" in incident_page.text

    md = client.get(f"/api/v1/incidents/{incident_id}/postmortem.md")
    assert md.status_code == 200
    assert md.headers["content-type"].startswith("text/markdown")
    assert "## 1. 摘要" in md.text and "## 8. 缺失项" in md.text
    assert "以下人工字段尚未填写" in md.text
    assert "审计链校验：**有效**" in md.text
    assert "回滚到上一 revision" in md.text and "验证 /quote 可查询" in md.text
    assert "验证样本：" in md.text and "耗时 120ms" in md.text

    # 5.3 步骤表必须连续，验证样本独立成段放在表格之后（防止样本段落截断 Markdown 表格）。
    section = md.text.split("### 5.3 执行步骤与验证样本（自动）", 1)[1].split("## 6.", 1)[0]
    section_lines = section.splitlines()
    idx = section_lines.index("| 阶段 | 步骤 | 动作 | 结果 | 耗时 | 目标 / 说明 |")
    table_block = []
    for line in section_lines[idx:]:
        if line == "":
            break
        table_block.append(line)
    assert len(table_block) == 8  # 表头 + 分隔行 + 6 个步骤
    assert all(line.startswith("|") for line in table_block)
    assert "**验证样本：**" in section
    assert section.index("**验证样本：**") > idx + len(table_block)

    # 只读：回放/复盘/导出的读取都不追加审计、不改链。
    assert audit_actions(incident_id) == before_actions
    assert _chain_entries() == entries_before


def test_replay_rollback_drill_marks_failure_samples_and_terminal(client):
    seed_demo_users()
    override_today("force_open")
    incident_id, run_id = make_run(client)
    assert process_queue(fake_executors(slow_quote_handler)) == 1
    run = get_run(run_id)
    assert run.status == "rolled_back"

    data = client.get(f"/api/v1/incidents/{incident_id}/replay").json()
    exec_items = _by_layer(data)["execution"]
    terminal = [item for item in exec_items if item["title"] == "验证未通过，自动回滚止损"]
    assert len(terminal) == 1
    assert "响应耗时 1500ms 超过阈值 800ms（共尝试 3 次）" in terminal[0]["detail"]
    assert terminal[0]["tone"] == "warn"
    assert not [item for item in exec_items if item["title"] == "执行完成并通过验证"]

    failed = [item for item in exec_items if item["step"] and item["step"]["status"] == "failed"]
    assert len(failed) == 1
    failed_step = failed[0]
    assert "响应耗时 1500ms 超过阈值 800ms" in failed_step["step"]["error"]
    assert len(failed_step["samples"]) == 3
    assert [sample["attempt"] for sample in failed_step["samples"]] == [1, 2, 3]
    assert all(sample["ok"] is False for sample in failed_step["samples"])
    assert all(sample["duration_ms"] == 1500 for sample in failed_step["samples"])
    assert [item for item in exec_items if item["step"] and item["step"]["status"] == "skipped"] == []

    # 回滚步骤真实执行成功（打开 Nginx 维护页）。
    rollback_steps = [item for item in exec_items if item["step"] and "回滚" in item["step"]["phase_label"]]
    assert len(rollback_steps) == 1
    assert rollback_steps[0]["step"]["status"] == "succeeded"
    assert rollback_steps[0]["samples"] == []

    md = client.get(f"/api/v1/incidents/{incident_id}/postmortem.md").text
    assert "## 5. 处置动作与验证" in md and "### 5.3 执行步骤与验证样本（自动）" in md
    assert "验证未通过" in md and "自动回滚" in md
    assert "响应耗时 1500ms 超过阈值 800ms" in md
    assert "回滚" in md and "Nginx 维护页" in md
    assert "以下人工字段尚未填写" in md


# --------------------------------------------------------------------------- 3. postmortem


def test_postmortem_put_permissions_validation_idempotency_and_audit(client):
    seed_demo_users()
    incident_id = create_incident(client)

    login_as(client, "approver1")
    denied = client.put(f"/api/v1/incidents/{incident_id}/postmortem", json={"root_cause": "x"})
    assert denied.status_code == 403
    assert audit_actions(incident_id).count("postmortem.updated") == 0

    login_as(client, "oncall")
    first = client.put(
        f"/api/v1/incidents/{incident_id}/postmortem",
        json={"impact_note": "  影响一  ", "root_cause": "根因 A", "owner": " oncall "},
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["incident_id"] == incident_id
    assert body["incident_no"] and body["markdown_path"] == f"/api/v1/incidents/{incident_id}/postmortem.md"
    assert body["changed_fields"] == ["impact_note", "root_cause", "owner"]
    assert body["postmortem"]["impact_note"] == "影响一"
    assert body["postmortem"]["root_cause"] == "根因 A"
    assert body["postmortem"]["owner"] == "oncall"
    assert body["postmortem"]["created_by"] == "user:oncall"
    assert body["missing_fields"] == ["response_review", "action_items"]
    assert body["missing_labels"] == ["处置复盘", "改进项"]
    payloads = audit_payloads("postmortem.updated")
    assert len(payloads) == 1
    assert payloads[0]["updated_fields"] == ["impact_note", "root_cause", "owner"]
    assert payloads[0]["updated_labels"] == ["影响补充", "根因分析", "复盘负责人"]
    assert payloads[0]["missing_fields"] == ["response_review", "action_items"]
    assert payloads[0]["owner"] == "oncall"

    # 重复保存相同内容：幂等，不写库也不写审计。
    repeat = client.put(
        f"/api/v1/incidents/{incident_id}/postmortem",
        json={"impact_note": "影响一", "root_cause": "根因 A", "owner": "oncall"},
    )
    assert repeat.status_code == 200
    assert repeat.json()["changed_fields"] == []
    assert len(audit_payloads("postmortem.updated")) == 1

    # 空串清空字段；只更新提交的字段。
    cleared = client.put(f"/api/v1/incidents/{incident_id}/postmortem", json={"root_cause": "   "})
    assert cleared.status_code == 200
    assert cleared.json()["changed_fields"] == ["root_cause"]
    assert cleared.json()["postmortem"]["root_cause"] == ""
    assert cleared.json()["postmortem"]["impact_note"] == "影响一"
    assert cleared.json()["missing_fields"] == ["root_cause", "response_review", "action_items"]
    assert len(audit_payloads("postmortem.updated")) == 2

    # 校验：未知字段、超长文本、超长负责人、非法类型。
    assert client.put(f"/api/v1/incidents/{incident_id}/postmortem", json={"unknown": "x"}).status_code == 422
    assert client.put(f"/api/v1/incidents/{incident_id}/postmortem", json={"root_cause": "x" * 4001}).status_code == 422
    assert client.put(f"/api/v1/incidents/{incident_id}/postmortem", json={"owner": "x" * 65}).status_code == 422
    assert client.put(f"/api/v1/incidents/{incident_id}/postmortem", json={"owner": ["a"]}).status_code == 422
    assert len(audit_payloads("postmortem.updated")) == 2

    # 管理员也可保存。
    login_as(client, "opsadmin")
    admin_save = client.put(
        f"/api/v1/incidents/{incident_id}/postmortem",
        json={"response_review": "管理员补充处置复盘", "action_items": "改进项 1", "owner": "opsadmin"},
    )
    assert admin_save.status_code == 200, admin_save.text
    assert admin_save.json()["missing_fields"] == ["root_cause"]
    assert admin_save.json()["changed_fields"] == ["response_review", "action_items", "owner"]
    assert admin_save.json()["postmortem"]["updated_by"] == "user:opsadmin"
    assert audit_payloads("postmortem.updated")[-1]["missing_fields"] == ["root_cause"]
    assert audit_actions(incident_id).count("postmortem.updated") == 3
    _chain_entries()


def test_postmortem_form_post_notices_and_role_readonly(client):
    seed_demo_users()
    incident_id = create_incident(client)
    login_as(client, "oncall")

    # 无 JS 时也能保存：普通表单 POST → 303 回放页。
    saved = client.post(
        f"/incidents/{incident_id}/postmortem",
        data={
            "impact_note": "表单影响补充",
            "root_cause": "表单根因",
            "response_review": "表单处置复盘",
            "action_items": "表单改进项",
            "owner": "oncall",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == f"/incidents/{incident_id}/replay?notice=postmortem_saved#postmortem"
    page = client.get(saved.headers["location"])
    assert page.status_code == 200
    html = page.text
    assert "复盘已保存" in html and "postmortem.updated" in html
    assert "复盘已完成" in html
    assert "postmortem-form" in html and "保存复盘" in html
    assert "表单根因" in html and "表单改进项" in html and "oncall" in html
    assert "pm-missing-note" not in html and "复盘已完成" in html
    assert f"action=\"/incidents/{incident_id}/postmortem\"" in html
    assert audit_actions(incident_id).count("postmortem.updated") == 1

    # 审批人只读：页面无表单，POST 表单被拒并回 notice=forbidden_role。
    login_as(client, "approver2")
    ro = client.get(f"/incidents/{incident_id}/replay")
    assert ro.status_code == 200
    ro_html = ro.text
    assert "postmortem-form" not in ro_html
    assert "当前角色只读查看；保存复盘需要值班员或管理员" in ro_html
    assert "表单根因" in ro_html
    denied = client.post(
        f"/incidents/{incident_id}/postmortem",
        data={"root_cause": "审批人篡改"},
        follow_redirects=False,
    )
    assert denied.status_code == 303
    assert denied.headers["location"] == f"/incidents/{incident_id}/replay?notice=forbidden_role#postmortem"
    denied_page = client.get(denied.headers["location"])
    assert "权限不足" in denied_page.text or "无权" in denied_page.text
    assert "审批人篡改" not in client.get(f"/api/v1/incidents/{incident_id}/postmortem.md").text

    # 超长字段：表单回 notice=postmortem_invalid，内容不变。
    login_as(client, "oncall")
    bad = client.post(
        f"/incidents/{incident_id}/postmortem",
        data={"root_cause": "x" * 4001},
        follow_redirects=False,
    )
    assert bad.status_code == 303
    assert bad.headers["location"] == f"/incidents/{incident_id}/replay?notice=postmortem_invalid#postmortem"
    bad_page = client.get(bad.headers["location"])
    assert "复盘保存失败" in bad_page.text
    data = client.get(f"/api/v1/incidents/{incident_id}/replay").json()
    assert data["postmortem"]["root_cause"] == "表单根因"
    assert audit_actions(incident_id).count("postmortem.updated") == 1


def test_postmortem_markdown_missing_markers_download_and_completion(client):
    incident_id, run_id = _success_run(client)
    md_url = f"/api/v1/incidents/{incident_id}/postmortem.md"

    empty = client.get(md_url)
    assert empty.status_code == 200
    assert "影响补充" in empty.text and "待补充" in empty.text
    assert "以下人工字段尚未填写" in empty.text
    assert "- 影响补充" in empty.text and "- 根因分析" in empty.text and "- 复盘负责人" in empty.text
    assert "复盘负责人：待补充" in empty.text
    assert "复盘最近保存：尚未保存" in empty.text
    assert "## 8. 缺失项" in empty.text

    saved = client.put(f"/api/v1/incidents/{incident_id}/postmortem", json=PM_FULL)
    assert saved.status_code == 200, saved.text
    assert saved.json()["missing_fields"] == []

    full = client.get(md_url)
    assert full.status_code == 200
    assert "复盘负责人：oncall" in full.text
    assert "复盘最近保存：" in full.text and "user:oncall" in full.text
    assert "无：复盘人工字段已填写完整。" in full.text
    assert "以下人工字段尚未填写" not in full.text
    assert "- 影响补充\n" not in full.text
    assert PM_FULL["root_cause"] in full.text
    assert PM_FULL["response_review"] in full.text
    assert PM_FULL["action_items"] in full.text
    assert "回滚到上一 revision" in full.text and "验证 /quote 可查询" in full.text
    assert "验证样本：" in full.text and "耗时 120ms" in full.text
    assert "### 5.3 执行步骤与验证样本（自动）" in full.text
    assert "`/api/v1/incidents/" in full.text

    # download=1 返回附件头；预览与回放读取都不写审计。
    before = audit_actions(incident_id)
    dl = client.get(md_url + "?download=1")
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("text/markdown")
    incident_no = _incident_no(client, incident_id)
    assert dl.headers["content-disposition"] == f'attachment; filename="dutyflow-postmortem-{incident_no}.md"'
    assert audit_actions(incident_id) == before
    assert audit_actions(incident_id).count("postmortem.updated") == 1


# --------------------------------------------------------------------------- 4. evidence bundle


def test_evidence_json_manifest_hashes_exports_and_audit(client):
    incident_id, run_id = _success_run(client)
    incident_no = _incident_no(client, incident_id)
    entries_before = _chain_entries()

    resp = client.get(f"/api/v1/incidents/{incident_id}/evidence?format=json")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    export_no = body["export_no"]
    assert export_no.startswith("EV-") and body["format"] == "json"
    assert body["schema"] == "dutyflow.evidence.response/v1"
    assert body["incident_no"] == incident_no
    assert body["generated_by"] == "user:oncall"
    assert body["generated_at_utc"] and body["generated_at_cst"]
    assert body["file_count"] == 7
    assert body["audit_append_skipped"] is False
    assert body["audit"]["valid"] is True and body["audit"]["broken_at"] is None
    assert body["audit"]["entries"] == entries_before

    files = body["files"]
    assert set(files) == {
        "incident.json", "timeline.json", "runs.json", "audit_incident.json",
        "audit_chain.json", "audit_verify.json", "postmortem.md",
    }
    manifest = body["manifest"]
    assert manifest["schema"] == "dutyflow.evidence/v1"
    assert manifest["export_no"] == export_no
    assert manifest["incident"]["id"] == incident_id and manifest["incident"]["incident_no"] == incident_no
    assert manifest["file_count"] == 7 and manifest["file_count"] == len(manifest["files"])
    assert manifest["missing_fields"] == ["impact_note", "root_cause", "response_review", "action_items", "owner"]
    assert manifest["missing_labels"] == ["影响补充", "根因分析", "处置复盘", "改进项", "复盘负责人"]
    assert manifest["audit_valid_at_export"] is True and manifest["audit"]["valid"] is True
    assert manifest["evidence"] == {
        "runs": 1,
        "timeline_items": len(json.loads(files["timeline.json"])["timeline"]),
        "narrative_count": len([i for i in json.loads(files["timeline.json"])["timeline"] if i["layer"] != "audit"]),
        "postmortem_markdown_bytes": len(files["postmortem.md"].encode("utf-8")),
    }

    # manifest 逐文件 SHA-256 / 字节数 / 摘要哈希全部可复算。
    digest_material = ""
    total_bytes = 0
    for entry in manifest["files"]:
        name = entry["path"]
        assert name in files
        text = files[name]
        assert entry["bytes"] == len(text.encode("utf-8"))
        assert entry["sha256"] == _sha(text), name
        assert entry["kind"] and entry["description"]
        digest_material += name + "\0" + entry["sha256"] + "\n"
        total_bytes += entry["bytes"]
    assert body["bundle_bytes"] == total_bytes == manifest["bundle_bytes"]
    assert body["bundle_sha256"] == _sha(digest_material) == manifest["bundle_sha256"]
    assert body["manifest_sha256"] == _sha(body["manifest_json"])
    assert json.loads(body["manifest_json"]) == manifest

    # 内容文件语义：事故快照、时间线、runs、审计、校验结果、复盘 Markdown。
    incident_doc = json.loads(files["incident.json"])
    assert incident_doc["incident"]["incident_no"] == incident_no
    assert incident_doc["incident"]["counts"]["steps"] == 6
    timeline_doc = json.loads(files["timeline.json"])
    assert timeline_doc["narrative_count"] == manifest["evidence"]["narrative_count"]
    assert len(timeline_doc["timeline"]) == manifest["evidence"]["timeline_items"]
    runs_doc = json.loads(files["runs.json"])
    assert runs_doc["runs"][0]["run_no"] == get_run(run_id).run_no
    assert len(runs_doc["runs"][0]["steps"]) == 6
    chain_doc = json.loads(files["audit_chain.json"])
    assert chain_doc["state"]["missing"] is False
    assert chain_doc["state"]["entries"] == entries_before
    assert len(chain_doc["entries"]) == entries_before
    assert chain_doc["entries"][0]["prev_hash"] == "0" * 64
    verify_doc = json.loads(files["audit_verify.json"])
    assert verify_doc["valid"] is True and verify_doc["broken_at"] is None
    assert verify_doc["entries"] == entries_before and verify_doc["incident_entries"] == 8
    incident_audit_doc = json.loads(files["audit_incident.json"])
    assert incident_audit_doc["audit_valid_at_export"] is True
    assert len(incident_audit_doc["entries"]) == 8
    assert "以下人工字段尚未填写" in files["postmortem.md"]

    # 导出动作本身写入审计链与导出记录。
    payloads = audit_payloads("evidence.exported")
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["export_no"] == export_no and payload["incident_no"] == incident_no
    assert payload["format"] == "json" and payload["file_count"] == 7
    assert payload["bundle_sha256"] == body["bundle_sha256"]
    assert payload["manifest_sha256"] == body["manifest_sha256"]
    assert payload["audit_valid_at_export"] is True and payload["broken_at"] is None
    assert payload["missing_fields"] == manifest["missing_fields"]
    assert audit_actions(incident_id).count("evidence.exported") == 1
    assert _chain_entries() == entries_before + 1
    assert _export_count() == 1
    with SessionLocal() as db:
        row = db.execute(select(EvidenceExport)).scalars().one()
        assert row.export_no == export_no and row.incident_id == incident_id
        assert row.audit_valid is True and row.audit_append_skipped is False
        assert row.manifest_sha256 == body["manifest_sha256"]
        assert row.manifest_json == manifest

    # 导出后回放：治理层与审计层都能看到 evidence.exported；导出记录回到 replay.exports。
    replay = client.get(f"/api/v1/incidents/{incident_id}/replay").json()
    gov = _by_layer(replay)["governance"]
    assert any(item["audit"] and item["audit"]["action"] == "evidence.exported" for item in gov)
    aud = _by_layer(replay)["audit"]
    assert any(item["audit"]["action"] == "evidence.exported" for item in aud)
    assert len(replay["exports"]) == 1
    assert replay["exports"][0]["export_no"] == export_no
    assert replay["exports"][0]["format"] == "json" and replay["exports"][0]["file_count"] == 7
    assert replay["exports"][0]["audit_valid"] is True
    assert replay["postmortem"]["has_record"] is False


def test_evidence_zip_contains_manifest_and_matches_hashes(client):
    incident_id, run_id = _success_run(client)
    incident_no = _incident_no(client, incident_id)
    resp = client.get(f"/api/v1/incidents/{incident_id}/evidence?format=zip&download=1")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/zip"
    disposition = resp.headers["content-disposition"]
    assert 'attachment; filename="dutyflow-evidence-' in disposition and disposition.endswith('.zip"')

    archive = zipfile.ZipFile(io.BytesIO(resp.content))
    names = archive.namelist()
    assert set(names) == {
        "incident.json", "timeline.json", "runs.json", "audit_incident.json",
        "audit_chain.json", "audit_verify.json", "postmortem.md", "manifest.json",
    }
    assert len(names) == 8
    manifest_bytes = archive.read("manifest.json")
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    export_no = manifest["export_no"]
    assert export_no.startswith("EV-")
    assert manifest["schema"] == "dutyflow.evidence/v1"
    assert manifest["export_no"] == export_no and manifest["export_no"] in disposition
    assert manifest["file_count"] == 7
    assert manifest["audit_valid_at_export"] is True and manifest["audit"]["valid"] is True
    assert manifest["bundle_bytes"] == sum(entry["bytes"] for entry in manifest["files"])
    digest_material = ""
    for entry in manifest["files"]:
        data = archive.read(entry["path"])
        assert len(data) == entry["bytes"]
        assert hashlib.sha256(data).hexdigest() == entry["sha256"]
        digest_material += entry["path"] + "\0" + entry["sha256"] + "\n"
    assert hashlib.sha256(digest_material.encode("utf-8")).hexdigest() == manifest["bundle_sha256"]
    assert manifest_bytes.decode("utf-8") == canonical_json(manifest)
    assert manifest["export_no"] == export_no

    verify_doc = json.loads(archive.read("audit_verify.json").decode("utf-8"))
    assert verify_doc["valid"] is True and verify_doc["broken_at"] is None
    assert verify_doc["export_no"] == export_no
    assert json.loads(archive.read("incident.json").decode("utf-8"))["incident"]["incident_no"] == incident_no
    assert "以下人工字段尚未填写" in archive.read("postmortem.md").decode("utf-8")
    assert "验证 /quote 可查询" in archive.read("runs.json").decode("utf-8") or "v2" in archive.read("runs.json").decode("utf-8")

    payloads = audit_payloads("evidence.exported")
    assert len(payloads) == 1 and payloads[0]["export_no"] == export_no
    assert payloads[0]["format"] == "zip" and payloads[0]["bundle_sha256"] == manifest["bundle_sha256"]
    assert payloads[0]["manifest_sha256"] == hashlib.sha256(manifest_bytes).hexdigest()
    assert _export_count() == 1
    with SessionLocal() as db:
        row = db.execute(select(EvidenceExport)).scalars().one()
        assert row.format == "zip" and row.manifest_sha256 == hashlib.sha256(manifest_bytes).hexdigest()
        assert row.manifest_json == manifest
    replay = client.get(f"/api/v1/incidents/{incident_id}/replay").json()
    assert replay["exports"][0]["export_no"] == export_no and replay["exports"][0]["format"] == "zip"


def test_evidence_format_validation_and_download_filename(client):
    seed_demo_users()
    incident_id = create_incident(client)
    login_as(client, "oncall")
    incident_no = _incident_no(client, incident_id)

    bad = client.get(f"/api/v1/incidents/{incident_id}/evidence?format=xml")
    assert bad.status_code == 422
    assert bad.json()["detail"] == "format 仅支持 json 或 zip"
    assert _export_count() == 0 and audit_payloads("evidence.exported") == []

    dl = client.get(f"/api/v1/incidents/{incident_id}/evidence?format=json&download=1")
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("application/json")
    body = dl.json()
    assert dl.headers["content-disposition"] == (
        f'attachment; filename="dutyflow-evidence-{incident_no}-{body["export_no"]}.json"'
    )
    assert body["missing_fields"] == ["impact_note", "root_cause", "response_review", "action_items", "owner"]
    assert body["audit_append_skipped"] is False
    assert _export_count() == 1


# --------------------------------------------------------------------------- 5. integrity


def test_evidence_marks_tampered_chain_invalid_and_locates_broken_at(client):
    incident_id, run_id = _success_run(client)
    with SessionLocal() as db:
        row = db.execute(
            select(AuditLog).where(AuditLog.incident_id == incident_id, AuditLog.action == "incident.created")
        ).scalars().first()
        assert row is not None
        tampered_id = row.id
        row.payload_json = {"tampered": True}
        db.commit()

    replay = client.get(f"/api/v1/incidents/{incident_id}/replay")
    assert replay.status_code == 200
    audit = replay.json()["audit"]
    assert audit["valid"] is False
    assert audit["broken_at"] == tampered_id
    assert "entry_hash 校验失败" in audit["reason"]

    resp = client.get(f"/api/v1/incidents/{incident_id}/evidence?format=json")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["audit_append_skipped"] is False
    assert body["audit"]["valid"] is False and body["audit"]["broken_at"] == tampered_id
    manifest = body["manifest"]
    assert manifest["audit_valid_at_export"] is False
    assert manifest["audit"]["valid"] is False and manifest["audit"]["broken_at"] == tampered_id
    assert "entry_hash 校验失败" in manifest["audit"]["reason"]
    verify_doc = json.loads(body["files"]["audit_verify.json"])
    assert verify_doc["valid"] is False and verify_doc["broken_at"] == tampered_id
    incident_audit_doc = json.loads(body["files"]["audit_incident.json"])
    assert incident_audit_doc["audit_valid_at_export"] is False
    assert incident_audit_doc["broken_at"] == tampered_id
    payload = audit_payloads("evidence.exported")[-1]
    assert payload["audit_valid_at_export"] is False and payload["broken_at"] == tampered_id
    with SessionLocal() as db:
        export_row = db.execute(select(EvidenceExport)).scalars().one()
        assert export_row.audit_valid is False and export_row.audit_broken_at == tampered_id
    md = client.get(f"/api/v1/incidents/{incident_id}/postmortem.md").text
    assert "审计链校验：**无效**" in md
    assert f"broken_at=#{tampered_id}" in md
    # 导出/回放读取不会“修复”被篡改的记录；链尾仍是原链尾之后的新记录。
    assert len(audit_actions(incident_id)) >= 9
    assert "evidence.exported" in audit_actions(incident_id)
    replay2 = client.get(f"/api/v1/incidents/{incident_id}/replay").json()
    assert replay2["audit"]["broken_at"] == tampered_id
    assert replay2["exports"][0]["audit_valid"] is False
    assert replay2["exports"][0]["audit_broken_at"] == tampered_id


def test_evidence_missing_chain_state_skips_audit_append_but_keeps_export(client):
    incident_id, run_id = _success_run(client)
    before_actions = audit_actions(incident_id)
    entries_before = _chain_entries()
    with SessionLocal() as db:
        state = db.get(AuditChainState, 1)
        assert state is not None
        db.delete(state)
        db.commit()

    first = client.get(f"/api/v1/incidents/{incident_id}/evidence?format=json")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["audit_append_skipped"] is True
    assert body["audit"]["valid"] is False
    assert body["audit"]["broken_at"] is not None
    assert "状态行缺失" in body["audit"]["reason"]
    manifest = body["manifest"]
    assert manifest["audit"]["valid"] is False and manifest["audit"]["broken_at"] == body["audit"]["broken_at"]
    assert manifest["audit_valid_at_export"] is False
    chain_doc = json.loads(body["files"]["audit_chain.json"])
    assert chain_doc["state"]["missing"] is True
    assert chain_doc["state"]["entries"] is None and chain_doc["state"]["last_hash"] is None
    verify_doc = json.loads(body["files"]["audit_verify.json"])
    assert verify_doc["valid"] is False and verify_doc["broken_at"] == body["audit"]["broken_at"]
    # 状态行缺失时拒绝重建链头：不追加 evidence.exported，但导出记录仍落库（取证不阻断）。
    assert audit_actions(incident_id) == before_actions
    assert audit_payloads("evidence.exported") == []
    assert _export_count() == 1
    with SessionLocal() as db:
        row = db.execute(select(EvidenceExport)).scalars().one()
        assert row.audit_append_skipped is True and row.audit_valid is False
        assert row.export_no == body["export_no"]
    replay = client.get(f"/api/v1/incidents/{incident_id}/replay").json()
    assert replay["audit"]["valid"] is False
    assert replay["exports"][0]["audit_append_skipped"] is True
    assert replay["exports"][0]["export_no"] == body["export_no"]
    assert all(not (item["audit"] and item["audit"]["action"] == "evidence.exported") for item in replay["timeline"])

    second = client.get(f"/api/v1/incidents/{incident_id}/evidence?format=zip")
    assert second.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(second.content))
    manifest2 = json.loads(archive.read("manifest.json").decode("utf-8"))
    assert manifest2["audit"]["valid"] is False
    assert manifest2["export_no"] != body["export_no"]
    assert _export_count() == 2
    assert audit_payloads("evidence.exported") == []
    replay2 = client.get(f"/api/v1/incidents/{incident_id}/replay").json()
    assert [e["export_no"] for e in replay2["exports"]] == [manifest2["export_no"], body["export_no"]]
    assert all(e["audit_append_skipped"] is True for e in replay2["exports"])


# --------------------------------------------------------------------------- 6. index / navigation


def test_replay_index_lists_postmortem_states_exports_and_governance(client):
    seed_demo_users()
    override_today("force_open")
    inc_a = create_incident(client)
    inc_b = create_incident(client)
    inc_c = create_incident(client)
    login_as(client, "oncall")
    no_a, no_b, no_c = (_incident_no(client, inc) for inc in (inc_a, inc_b, inc_c))

    # A：完整复盘 + 导出；B：部分复盘；C：未填写。
    _, run_a = make_run(client, incident_id=inc_a)
    assert process_queue(fake_executors(ok_handler)) == 1
    assert get_run(run_a).status == "succeeded"
    full = client.put(f"/api/v1/incidents/{inc_a}/postmortem", json=PM_FULL)
    assert full.status_code == 200 and full.json()["missing_fields"] == []
    partial = client.put(
        f"/api/v1/incidents/{inc_b}/postmortem",
        json={"impact_note": "仅补充影响", "root_cause": "待排查"},
    )
    assert partial.status_code == 200
    assert partial.json()["missing_fields"] == ["response_review", "action_items", "owner"]
    exported = client.get(f"/api/v1/incidents/{inc_a}/evidence?format=json")
    assert exported.status_code == 200
    export_no = exported.json()["export_no"]

    # 回放 API 的复盘状态与导出记录。
    data_a = client.get(f"/api/v1/incidents/{inc_a}/replay").json()
    assert data_a["postmortem"]["has_record"] is True and data_a["postmortem"]["missing_fields"] == []
    assert data_a["postmortem"]["owner"] == "oncall"
    assert [e["export_no"] for e in data_a["exports"]] == [export_no]
    data_b = client.get(f"/api/v1/incidents/{inc_b}/replay").json()
    assert data_b["postmortem"]["missing_fields"] == ["response_review", "action_items", "owner"]
    assert data_b["exports"] == []
    data_c = client.get(f"/api/v1/incidents/{inc_c}/replay").json()
    assert data_c["postmortem"]["has_record"] is False and data_c["exports"] == []
    assert data_c["postmortem"]["missing_fields"] == [
        "impact_note", "root_cause", "response_review", "action_items", "owner",
    ]

    # 复盘台账：统计 + 三种状态标签 + 导出编号 + 每条入口。
    index = client.get("/replay")
    assert index.status_code == 200
    html = index.text
    assert "复盘台账" in html and "事故复盘台账" in html
    for no in (no_a, no_b, no_c):
        assert no in html
    for inc in (inc_a, inc_b, inc_c):
        assert f'href="/incidents/{inc}/replay"' in html
    assert "复盘已完成" in html and "待补充 3 项" in html and "未填写" in html
    assert export_no in html
    assert "回放与复盘" in html and 'href="/replay"' in html
    assert "M5" in html and "postmortem.updated" in html and "evidence.exported" in html
    # 台账统计：总 3 / 待补充 2（部分 1 + 未填 1）/ 已完成 1 / 导出 1。
    assert '<span class="stat-value mono">3</span>' in html
    assert '<span class="stat-value mono">1</span>' in html
    assert "证据包导出" in html and "复盘已完成" in html
    assert "data-watch-url" not in html

    # 治理层：导出记录出现在回放里（时间窗内 incident 的 evidence.exported）。
    gov = _by_layer(data_a)["governance"]
    exported_gov = [
        item for item in gov if item["audit"] and item["audit"]["action"] == "evidence.exported"
    ]
    assert len(exported_gov) == 1
    assert any(item["audit"] and item["audit"]["action"] == "postmortem.updated" for item in gov)
    assert export_no in exported_gov[0]["detail"]
    assert exported_gov[0]["facts"]
    assert "evidence.exported" in audit_actions(inc_a)
    assert "postmortem.updated" in audit_actions(inc_a)
    assert "postmortem.updated" in audit_actions(inc_b)
    _chain_entries()


def test_replay_page_without_js_renders_all_items_and_layers(client):
    incident_id, run_id = _success_run(client)
    data = client.get(f"/api/v1/incidents/{incident_id}/replay").json()
    html = client.get(f"/incidents/{incident_id}/replay").text
    # 无 JS 降级：全部层（含审计层）条目都直接输出；没有服务端隐藏类。
    assert html.count("data-replay-item") == len(data["timeline"])
    assert "is-hidden" not in html
    assert html.count('data-replay-layer="') == 6
    for key in ("all", "event", "approval", "execution", "governance", "audit"):
        assert f'data-replay-layer="{key}"' in html
    assert "data-replay-prev" in html and "data-replay-next" in html and "data-replay-toggle" in html
    assert "data-replay-all" in html and "data-replay-foot-text" in html
    assert "data-layer=\"audit\"" in html and "data-layer=\"execution\"" in html
    assert "data-watch-url" not in html and "data-watch-interval" not in html
    # 回放页脚/说明与 M5 导航、页脚文案。
    assert "回放到此结束 · 共" in html and "条记录（含审计层）" in html
    assert "复盘台账" in html and 'href="/replay"' in html
    assert "事故回放 · 复盘 · 证据导出" in html and ">M5</span>" in html
    assert "回放与复盘" in client.get(f"/incidents/{incident_id}").text
    assert "回放与复盘" in client.get("/replay").text
    assert "回放与复盘" in client.get("/").text
    assert "回放与复盘" in client.get("/runbooks").text
