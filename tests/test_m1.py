from typing import Any, Dict

from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditLog

AUTH = {"Authorization": "Bearer test-token"}


def sample_payload(
    group_key: str = "alertname=HighLatency,service=market-query-svc",
    alertname: str = "HighLatency",
    service: str = "market-query-svc",
    severity: str = "critical",
    fingerprint: str = "d1e2f3a4b5c6d7e8",
    summary: str = "行情查询接口 P99 延迟超过 800ms",
) -> Dict[str, Any]:
    return {
        "version": "4",
        "groupKey": group_key,
        "status": "firing",
        "receiver": "dutyflow",
        "groupLabels": {"alertname": alertname, "service": service},
        "commonLabels": {"alertname": alertname, "service": service, "severity": severity},
        "commonAnnotations": {
            "summary": summary,
            "description": "demo 行情服务出现延迟升高，可能影响盘前查询。",
        },
        "externalURL": "http://alertmanager:9093",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": alertname,
                    "service": service,
                    "severity": severity,
                    "instance": "market-query-svc-7d9c:9102",
                },
                "annotations": {"summary": summary, "description": "demo 描述"},
                "startsAt": "2026-12-23T10:05:00Z",
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus:9090/graph",
                "fingerprint": fingerprint,
            }
        ],
    }


def post_alert(client, payload: Dict[str, Any], headers: Dict[str, str] = AUTH):
    return client.post("/api/v1/webhooks/alertmanager", json=payload, headers=headers)


def test_webhook_creates_incident_and_dedupes(auth_client):
    payload = sample_payload()

    first = post_alert(auth_client, payload)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["status"] == "accepted"
    assert body["duplicate"] is False
    assert body["alerts_created"] == 1
    assert body["incident_no"].startswith("INC-")

    second = post_alert(auth_client, payload)
    assert second.status_code == 200, second.text
    duplicate = second.json()
    assert duplicate["duplicate"] is True
    assert duplicate["incident_id"] == body["incident_id"]
    assert duplicate["incident_no"] == body["incident_no"]
    assert duplicate["alerts_created"] == 0

    listed = auth_client.get("/api/v1/incidents")
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1
    assert items[0]["id"] == body["incident_id"]

    detail_resp = auth_client.get(f"/api/v1/incidents/{body['incident_id']}")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["incident_no"] == body["incident_no"]
    assert detail["title"] == "market-query-svc: 行情查询接口 P99 延迟超过 800ms"
    assert detail["service"] == "market-query-svc"
    assert detail["severity"] == "critical"
    assert detail["status"] == "open"
    assert len(detail["alerts"]) == 1
    assert detail["alerts"][0]["fingerprint"] == "d1e2f3a4b5c6d7e8"
    assert detail["alerts"][0]["ends_at"] is None  # 0001-01-01 不写入 DB
    assert [event["event_type"] for event in detail["events"]] == [
        "incident_created",
        "alert_received",
    ]
    assert len(detail["audit"]) == 1
    assert detail["audit"][0]["action"] == "incident.created"
    assert detail["audit"][0]["actor"] == "system:alertmanager"

    verify = auth_client.get("/api/v1/audit/verify")
    assert verify.status_code == 200
    assert verify.json()["valid"] is True
    # 登录 1 条 + 事故建档 1 条
    assert verify.json()["entries"] == 2

    page = auth_client.get("/")
    assert page.status_code == 200
    assert "事故值班台" in page.text
    assert body["incident_no"] in page.text
    detail_page = auth_client.get(f"/incidents/{body['incident_id']}")
    assert detail_page.status_code == 200
    assert body["incident_no"] in detail_page.text
    assert "审计链" in detail_page.text


def test_webhook_requires_bearer_token(auth_client):
    missing = post_alert(auth_client, sample_payload(), headers={})
    assert missing.status_code == 401
    wrong = post_alert(auth_client, sample_payload(), headers={"Authorization": "Bearer wrong"})
    assert wrong.status_code == 401
    assert auth_client.get("/api/v1/incidents").json() == []


def test_resolved_only_webhook_is_ignored(auth_client):
    payload = sample_payload()
    payload["status"] = "resolved"
    payload["alerts"][0]["status"] = "resolved"
    response = post_alert(auth_client, payload)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ignored"
    assert body["duplicate"] is False
    assert auth_client.get("/api/v1/incidents").json() == []


def test_distinct_alert_groups_create_distinct_incidents(auth_client):
    first = post_alert(auth_client, sample_payload())
    second = post_alert(
        auth_client,
        sample_payload(
            group_key="alertname=HighLatency,service=order-gateway",
            alertname="HighLatency",
            service="order-gateway",
            severity="warning",
            fingerprint="f9e8d7c6b5a49382",
            summary="订单网关 P99 延迟超过 1s",
        ),
    )
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["incident_id"] != second.json()["incident_id"]
    assert len(auth_client.get("/api/v1/incidents").json()) == 2
    verify = auth_client.get("/api/v1/audit/verify").json()
    assert verify["valid"] is True
    assert verify["entries"] == 3  # 登录 1 条 + 两次事故建档


def test_audit_chain_detects_tampering(client, login):
    response = post_alert(client, sample_payload())
    assert response.status_code == 200
    with SessionLocal() as db:
        entry = db.execute(
            select(AuditLog).where(AuditLog.action == "incident.created")
        ).scalar_one()
        tampered = dict(entry.payload_json)
        tampered["title"] = "tampered title"
        entry.payload_json = tampered
        db.commit()
    # 事故建档是链上第 1 条；登录审计是第 2 条，不改变被篡改条目的位置。
    assert login().status_code == 303
    verify = client.get("/api/v1/audit/verify")
    assert verify.status_code == 200
    body = verify.json()
    assert body["valid"] is False
    assert body["broken_at"] == 1
    assert "entry_hash" in body["reason"]


def test_health_and_ready_are_public(client):
    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    ready = client.get("/readyz")
    assert ready.status_code == 200
    body = ready.json()
    assert body["status"] == "ok"
    assert body["checks"]["database"] == "ok"
    assert body["checks"]["dedupe"] == "ok"
    assert body["checks"]["dedupe_backend"] == "memory"
