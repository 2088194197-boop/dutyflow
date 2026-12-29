from __future__ import annotations

import importlib.util
import time
from pathlib import Path
from typing import Any, Dict

import yaml
from sqlalchemy import select

from app.db import SessionLocal
from app.messaging import get_event_publisher
from app.models import AuditLog, Incident, Notification
from app.services.incident_actions import normalize_note
from app.workers.notifier import format_oncall_message, process_event

ROOT = Path(__file__).resolve().parent.parent
AUTH = {"Authorization": "Bearer test-token"}


def sample_payload(
    *,
    group_key: str = "alertname=HighLatency,service=market-query-svc",
    fingerprint: str = "d1e2f3a4b5c6d7e8",
    alert_status: str = "firing",
) -> Dict[str, Any]:
    return {
        "version": "4",
        "groupKey": group_key,
        "status": alert_status,
        "receiver": "dutyflow",
        "groupLabels": {"alertname": "HighLatency", "service": "market-query-svc"},
        "commonLabels": {
            "alertname": "HighLatency",
            "service": "market-query-svc",
            "severity": "critical",
        },
        "commonAnnotations": {
            "summary": "行情查询接口 P99 延迟超过 800ms",
            "description": "demo 行情服务出现延迟升高，可能影响盘前查询。",
        },
        "externalURL": "http://alertmanager:9093",
        "alerts": [
            {
                "status": alert_status,
                "labels": {
                    "alertname": "HighLatency",
                    "service": "market-query-svc",
                    "severity": "critical",
                    "instance": "market-query-svc-7d9c:9102",
                },
                "annotations": {"summary": "行情查询接口 P99 延迟超过 800ms", "description": "demo 描述"},
                "startsAt": "2026-12-23T10:05:00Z",
                "endsAt": "2026-12-23T10:15:00Z" if alert_status == "resolved" else "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus:9090/graph",
                "fingerprint": fingerprint,
            }
        ],
    }


def post_alert(client, payload: Dict[str, Any]):
    return client.post("/api/v1/webhooks/alertmanager", json=payload, headers=AUTH)


def create_incident(client) -> Dict[str, Any]:
    response = post_alert(client, sample_payload())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "accepted" and body["duplicate"] is False
    return body


def audit_actions(client, incident_id: int):
    detail = client.get(f"/api/v1/incidents/{incident_id}")
    assert detail.status_code == 200, detail.text
    return detail.json()


def test_anonymous_cannot_call_m2_endpoints(client):
    assert client.post("/api/v1/incidents/1/acknowledge", json={}).status_code == 401
    assert client.post("/api/v1/incidents/1/resolve", json={}).status_code == 401
    assert client.get("/api/v1/notifications").status_code == 401
    form = client.post(
        "/incidents/1/acknowledge",
        data={"note": "x"},
        follow_redirects=False,
    )
    assert form.status_code == 303
    assert form.headers["location"].startswith("/login?next=")


def test_acknowledge_then_resolve_api_flow(auth_client, events):
    created = create_incident(auth_client)
    incident_id = created["incident_id"]
    assert [e["event_type"] for e in events] == ["incident.created"]

    ack = auth_client.post(
        f"/api/v1/incidents/{incident_id}/acknowledge",
        json={"note": "  已联系行情组，正在排查  "},
    )
    assert ack.status_code == 200, ack.text
    body = ack.json()
    assert body["status"] == "acknowledged"
    assert body["acknowledged_at"] is not None
    assert body["resolved_at"] is None
    assert [e["event_type"] for e in body["events"]] == [
        "incident_created",
        "alert_received",
        "incident_acknowledged",
    ]
    ack_event = body["events"][-1]
    assert ack_event["actor"] == "user:opsadmin"
    assert ack_event["message"] == "值班员确认接手：已联系行情组，正在排查"
    assert ack_event["payload_json"]["from_status"] == "open"
    assert ack_event["payload_json"]["to_status"] == "acknowledged"
    assert ack_event["payload_json"]["note"] == "已联系行情组，正在排查"

    assert [a["action"] for a in body["audit"]] == ["incident.created", "incident.acknowledged"]
    ack_audit = body["audit"][-1]
    assert ack_audit["actor"] == "user:opsadmin"
    assert ack_audit["payload_json"]["note"] == "已联系行情组，正在排查"
    assert ack_audit["payload_json"]["from_status"] == "open"
    assert ack_audit["payload_json"]["ip"]

    assert [e["event_type"] for e in events] == ["incident.created", "incident.acknowledged"]
    assert events[-1]["actor"] == "user:opsadmin"
    assert events[-1]["note"] == "已联系行情组，正在排查"
    assert events[-1]["status"] == "acknowledged"

    # 重复确认：409，不追加时间线/审计/事件
    again = auth_client.post(f"/api/v1/incidents/{incident_id}/acknowledge", json={})
    assert again.status_code == 409
    assert "already acknowledged" in again.json()["detail"]
    assert len(get_event_publisher().events) == 2

    resolve = auth_client.post(
        f"/api/v1/incidents/{incident_id}/resolve",
        json={"note": "延迟回落，指标恢复正常"},
    )
    assert resolve.status_code == 200, resolve.text
    done = resolve.json()
    assert done["status"] == "resolved"
    assert done["resolved_at"] is not None
    assert [e["event_type"] for e in done["events"]] == [
        "incident_created",
        "alert_received",
        "incident_acknowledged",
        "incident_resolved",
    ]
    assert done["events"][-1]["payload_json"]["implicit_ack"] is False
    assert done["events"][-1]["message"] == "值班员标记事故已恢复：延迟回落，指标恢复正常"
    assert [a["action"] for a in done["audit"]] == [
        "incident.created",
        "incident.acknowledged",
        "incident.resolved",
    ]
    assert done["audit"][-1]["actor"] == "user:opsadmin"
    assert [e["event_type"] for e in events] == [
        "incident.created",
        "incident.acknowledged",
        "incident.resolved",
    ]
    assert events[-1]["note"] == "延迟回落，指标恢复正常"
    assert events[-1]["status"] == "resolved"

    # 闭环后不能再操作
    assert auth_client.post(f"/api/v1/incidents/{incident_id}/acknowledge", json={}).status_code == 409
    assert auth_client.post(f"/api/v1/incidents/{incident_id}/resolve", json={}).status_code == 409

    verify = auth_client.get("/api/v1/audit/verify").json()
    assert verify["valid"] is True
    # 登录 1 + 建档 1 + 确认 1 + 恢复 1
    assert verify["entries"] == 4


def test_resolve_from_open_records_implicit_ack(auth_client, events):
    created = create_incident(auth_client)
    incident_id = created["incident_id"]
    none_action = auth_client.post(f"/api/v1/incidents/{incident_id}/resolve", json={"note": "   "})
    assert none_action.status_code == 200, none_action.text
    body = none_action.json()
    assert body["status"] == "resolved"
    assert body["acknowledged_at"] is not None
    assert body["acknowledged_at"] == body["resolved_at"]
    assert body["events"][-1]["event_type"] == "incident_resolved"
    assert body["events"][-1]["payload_json"]["from_status"] == "open"
    assert body["events"][-1]["payload_json"]["implicit_ack"] is True
    assert body["events"][-1]["message"] == "值班员标记事故已恢复"
    assert body["audit"][-1]["payload_json"]["implicit_ack"] is True
    assert body["audit"][-1]["payload_json"]["note"] is None
    assert events[-1]["event_type"] == "incident.resolved"
    assert events[-1]["note"] is None

    verify = auth_client.get("/api/v1/audit/verify").json()
    assert verify["valid"] is True
    assert verify["entries"] == 3  # 登录 + 建档 + 恢复


def test_note_validation_and_truncation(auth_client):
    assert normalize_note("  abc  ") == "abc"
    assert normalize_note("   ") is None
    assert normalize_note(None) is None
    assert len(normalize_note("x" * 400)) == 300

    created = create_incident(auth_client)
    incident_id = created["incident_id"]
    too_long = auth_client.post(
        f"/api/v1/incidents/{incident_id}/acknowledge", json={"note": "x" * 400}
    )
    assert too_long.status_code == 422
    assert audit_actions(auth_client, incident_id)["status"] == "open"

    # 表单路径走 normalize_note：超长截断为 300，而不是报错
    form = auth_client.post(
        f"/incidents/{incident_id}/acknowledge",
        data={"note": "y" * 400},
        follow_redirects=False,
    )
    assert form.status_code == 303
    detail = audit_actions(auth_client, incident_id)
    assert detail["status"] == "acknowledged"
    ack_event = detail["events"][-1]
    assert ack_event["payload_json"]["note"] == "y" * 300
    assert ack_event["message"] == "值班员确认接手：" + "y" * 300


def test_form_actions_notices_and_errors(auth_client):
    created = create_incident(auth_client)
    incident_id = created["incident_id"]

    open_page = auth_client.get(f"/incidents/{incident_id}")
    assert open_page.status_code == 200
    assert "确认接手" in open_page.text
    assert "先止损失，再定位" in open_page.text

    ack = auth_client.post(
        f"/incidents/{incident_id}/acknowledge",
        data={"note": "已接手排查"},
        follow_redirects=False,
    )
    assert ack.status_code == 303
    assert ack.headers["location"] == f"/incidents/{incident_id}?notice=acked"
    acked_page = auth_client.get(f"/incidents/{incident_id}?notice=acked")
    assert acked_page.status_code == 200
    assert "已确认接手" in acked_page.text
    assert "已接手，继续处置" in acked_page.text
    assert "标记恢复" in acked_page.text

    # 重复确认：表单回 303 + 冲突提示，不产生新审计
    repeat_ack = auth_client.post(
        f"/incidents/{incident_id}/acknowledge",
        data={"note": "重复"},
        follow_redirects=False,
    )
    assert repeat_ack.status_code == 303
    assert repeat_ack.headers["location"] == f"/incidents/{incident_id}?notice=already_acknowledged"
    warn_page = auth_client.get(f"/incidents/{incident_id}?notice=already_acknowledged")
    assert "事故已被确认接手" in warn_page.text
    assert len(audit_actions(auth_client, incident_id)["audit"]) == 2  # 建档 + 确认

    resolve = auth_client.post(
        f"/incidents/{incident_id}/resolve",
        data={"note": "已恢复"},
        follow_redirects=False,
    )
    assert resolve.status_code == 303
    assert resolve.headers["location"] == f"/incidents/{incident_id}?notice=resolved"
    closed_page = auth_client.get(f"/incidents/{incident_id}?notice=resolved")
    assert closed_page.status_code == 200
    assert "已标记恢复" in closed_page.text
    assert "事故已闭环，证据已归档" in closed_page.text
    # 闭环后不再出现处置表单/按钮，只保留闭环状态块
    assert "action-form" not in closed_page.text
    assert "action-closed" in closed_page.text

    repeat_resolve = auth_client.post(
        f"/incidents/{incident_id}/resolve", data={}, follow_redirects=False
    )
    assert repeat_resolve.status_code == 303
    assert repeat_resolve.headers["location"] == f"/incidents/{incident_id}?notice=already_resolved"
    assert "该事故已标记恢复，不能再次确认或恢复" in auth_client.get(
        f"/incidents/{incident_id}?notice=already_resolved"
    ).text

    # 不存在的事故：JSON API 404；表单（浏览器 Accept）渲染 404 页面
    missing_api = auth_client.post("/api/v1/incidents/999999/acknowledge", json={})
    assert missing_api.status_code == 404
    assert missing_api.json()["detail"] == "incident not found"
    missing_form = auth_client.post(
        "/incidents/999999/acknowledge",
        data={},
        headers={"Accept": "text/html"},
    )
    assert missing_form.status_code == 404
    assert "页面不存在" in missing_form.text


def test_actor_comes_from_session_not_request_header(auth_client):
    created = create_incident(auth_client)
    incident_id = created["incident_id"]
    response = auth_client.post(
        f"/api/v1/incidents/{incident_id}/acknowledge",
        json={"note": "伪造尝试"},
        headers={"X-Actor": "user:evil", "X-Real-IP": "203.0.113.9"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["audit"][-1]["actor"] == "user:opsadmin"
    assert body["audit"][-1]["payload_json"]["ip"] == "203.0.113.9"


def test_resolved_alert_records_recovery_but_keeps_incident_open(auth_client):
    created = create_incident(auth_client)
    incident_id = created["incident_id"]

    resolved = post_alert(auth_client, sample_payload(alert_status="resolved"))
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()
    assert body["status"] == "accepted"
    assert body["duplicate"] is False
    assert body["alerts_resolved"] == 1
    assert "仍需值班员显式标记恢复" in body["message"]

    # 重复的 resolved 通知不重复记账
    duplicate = post_alert(auth_client, sample_payload(alert_status="resolved"))
    assert duplicate.status_code == 200
    dup_body = duplicate.json()
    assert dup_body["duplicate"] is True
    assert dup_body["alerts_resolved"] == 0

    detail = audit_actions(auth_client, incident_id)
    assert detail["status"] == "open"
    assert detail["resolved_at"] is None
    assert detail["alerts"][0]["status"] == "resolved"
    assert detail["alerts"][0]["ends_at"] is not None
    assert [e["event_type"] for e in detail["events"]] == [
        "incident_created",
        "alert_received",
        "alert_resolved",
    ]
    assert detail["events"][-1]["message"] == "告警已恢复：HighLatency（critical）"
    assert [a["action"] for a in detail["audit"]] == ["incident.created", "alert.resolved"]
    assert detail["audit"][-1]["actor"] == "system:alertmanager"
    assert "告警恢复不自动关闭事故" in detail["audit"][-1]["payload_json"]["note"]

    page = auth_client.get(f"/incidents/{incident_id}")
    assert "告警已恢复" in page.text

    # 值班员显式恢复后才闭环
    done = auth_client.post(f"/api/v1/incidents/{incident_id}/resolve", json={"note": "人工确认恢复"})
    assert done.status_code == 200
    assert done.json()["status"] == "resolved"


def test_notifier_process_event_is_idempotent_and_notifications_api(auth_client, events):
    created = create_incident(auth_client)
    incident_id = created["incident_id"]
    auth_client.post(f"/api/v1/incidents/{incident_id}/acknowledge", json={"note": "接手"})
    auth_client.post(f"/api/v1/incidents/{incident_id}/resolve", json={"note": "恢复"})
    assert [e["event_type"] for e in events] == [
        "incident.created",
        "incident.acknowledged",
        "incident.resolved",
    ]

    with SessionLocal() as db:
        first = process_event(db, events[0])
        assert first is not None
        assert first.event_key == events[0]["event_id"]
        assert first.event_type == "incident.created"
        assert first.incident_id == incident_id
        assert first.incident_no == created["incident_no"]
        assert first.channel == "simulated-oncall"
        assert first.message.startswith("【模拟值班群】新事故已建档：")
        assert "级别 critical" in first.message
        assert "服务 market-query-svc" in first.message
        assert "操作者 system:alertmanager" in first.message
        assert first.payload_json["event_id"] == events[0]["event_id"]
        assert first.payload_json["status"] == "open"

        # 同一条事件重复投递：返回已有记录，不新增
        duplicate = process_event(db, events[0])
        assert duplicate is not None
        assert duplicate.id == first.id
        assert db.query(Notification).count() == 1

        second = process_event(db, events[1])
        assert second is not None and second.incident_id == incident_id
        assert second.payload_json["actor"] == "user:opsadmin"
        assert second.payload_json["note"] == "接手"
        third = process_event(db, events[2])
        assert third is not None and third.payload_json["status"] == "resolved"
        assert db.query(Notification).count() == 3

    listed = auth_client.get("/api/v1/notifications")
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 3
    assert [item["event_type"] for item in items] == [
        "incident.resolved",
        "incident.acknowledged",
        "incident.created",
    ]
    assert all(item["channel"] == "simulated-oncall" for item in items)
    assert items[0]["incident_id"] == incident_id
    assert items[0]["message"].startswith("【模拟值班群】事故已恢复闭环：")

    limited = auth_client.get("/api/v1/notifications?limit=2")
    assert limited.status_code == 200
    assert len(limited.json()) == 2


def test_notifier_drops_invalid_events_and_detaches_missing_incident(auth_client):
    with SessionLocal() as db:
        assert process_event(db, "not-a-dict") is None  # type: ignore[arg-type]
        assert process_event(db, {"event_type": "incident.created"}) is None
        assert process_event(db, {"event_id": "e1"}) is None

        orphan = process_event(
            db,
            {
                "event_id": "orphan-1",
                "event_type": "incident.created",
                "incident_id": 999999,
                "incident_no": "INC-ORPHAN",
                "severity": "warning",
                "service": "ghost-svc",
                "actor": "system:test",
                "message": "孤立事件",
                "status": "open",
            },
        )
        assert orphan is not None
        assert orphan.incident_id is None
        assert orphan.incident_no == "INC-ORPHAN"

    assert format_oncall_message({"event_type": "incident.resolved", "incident_no": "INC-X"}) == (
        "【模拟值班群】事故恢复闭环：INC-X｜级别 -｜服务 -｜操作者 -"
    )
    long_msg = format_oncall_message(
        {"event_type": "incident.created", "message": "x" * 600, "severity": "critical"}, max_len=80
    )
    assert len(long_msg) == 80


def test_observability_configs_and_migration_assets():
    prometheus = yaml.safe_load((ROOT / "deploy/prometheus/prometheus.yml").read_text(encoding="utf-8"))
    assert prometheus["global"]["scrape_interval"] == "5s"
    assert prometheus["rule_files"] == ["/etc/prometheus/alerts.yml"]
    assert prometheus["alerting"]["alertmanagers"][0]["static_configs"][0]["targets"] == [
        "alertmanager:9093"
    ]
    job = prometheus["scrape_configs"][0]
    assert job["job_name"] == "market-query-svc"
    assert job["metrics_path"] == "/metrics"
    assert job["static_configs"][0]["targets"] == ["market-query-svc:9102"]
    k8s_job = prometheus["scrape_configs"][1]
    assert k8s_job["job_name"] == "market-query-k8s"
    assert k8s_job["static_configs"][0]["targets"] == ["10.0.2.1:30002"]

    rules = yaml.safe_load((ROOT / "deploy/prometheus/alerts.yml").read_text(encoding="utf-8"))
    group = rules["groups"][0]
    assert group["name"] == "dutyflow-alerts"
    assert group["interval"] == "5s"
    alert = group["rules"][0]
    assert alert["alert"] == "HighLatency"
    assert alert["for"] == "15s"
    assert alert["expr"] == (
        'histogram_quantile(0.99, sum(rate(http_request_duration_seconds_bucket'
        '{job=~"market-query-svc|market-query-k8s"}[30s])) by (le, release)) > 0.8'
    )
    assert alert["labels"] == {
        "severity": "critical",
        "service": "market-query-svc",
        "team": "dutyflow",
        "release": "{{ $labels.release }}",
    }
    assert alert["annotations"]["summary"] == "行情查询接口 P99 延迟超过 800ms"
    assert "printf" in alert["annotations"]["description"]

    am = yaml.safe_load((ROOT / "deploy/alertmanager/alertmanager.yml").read_text(encoding="utf-8"))
    assert am["global"]["resolve_timeout"] == "1m"
    route = am["route"]
    assert route["receiver"] == "dutyflow-webhook"
    assert route["group_by"] == ["alertname", "service", "release"]
    assert route["group_wait"] == "5s"
    assert route["group_interval"] == "10s"
    assert route["repeat_interval"] == "2m"
    receiver = am["receivers"][0]
    assert receiver["name"] == "dutyflow-webhook"
    webhook = receiver["webhook_configs"][0]
    assert webhook["url"] == "http://nginx/api/v1/webhooks/alertmanager"
    assert webhook["send_resolved"] is True
    auth = webhook["http_config"]["authorization"]
    assert auth["type"] == "Bearer"
    assert auth["credentials_file"] == "/etc/alertmanager/webhook_token"

    sql002 = (ROOT / "sql/002_m2_notifications.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS notifications" in sql002
    assert "uk_notifications_event_key" in sql002
    assert "FOREIGN KEY (incident_id) REFERENCES incidents (id) ON DELETE SET NULL" in sql002

    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    for name in ("mysql", "redis", "rabbitmq", "app", "nginx", "market-query-svc", "prometheus", "alertmanager", "notifier"):
        assert name in services, name
    assert services["market-query-svc"]["ports"] == ["127.0.0.1:9102:9102"]
    assert services["prometheus"]["ports"] == ["127.0.0.1:9090:9090"]
    assert services["alertmanager"]["ports"] == ["127.0.0.1:9093:9093"]
    assert services["alertmanager"]["user"] == "0:0"
    assert services["notifier"]["command"] == ["python", "-m", "app.workers.notifier"]
    assert "MESSAGING_BACKEND" in services["app"]["environment"]
    assert "MESSAGING_BACKEND" in services["notifier"]["environment"]
    assert "prometheus_data" in compose["volumes"] and "alertmanager_data" in compose["volumes"]

    spec = importlib.util.spec_from_file_location("dutyflow_migrate", ROOT / "scripts/migrate.py")
    migrate = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(migrate)
    statements = migrate._split_statements("-- comment\nSET NAMES utf8mb4;\nCREATE TABLE t (id INT);\n")
    assert statements == ["SET NAMES utf8mb4", "CREATE TABLE t (id INT)"]
    assert [p.name for p in migrate._iter_sql_files()] == [
        "001_init.sql",
        "002_m2_notifications.sql",
        "003_m3_runbooks.sql",
        "004_m4_executor.sql",
        "005_m5_postmortem.sql",
    ]
    assert migrate.main(["--status"]) == 0
