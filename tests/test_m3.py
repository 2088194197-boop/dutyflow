from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditLog, FreezeOverride, IncidentEvent, RunbookApproval, RunbookRun
from app.services.change_window import (
    ChangeWindowError,
    clear_override,
    evaluate_change_window,
    set_override,
)
from app.services.runbook_workflow import (
    RunbookError,
    approve_run,
    execute_run,
    plan_run,
    reject_run,
    request_approval,
)
from app.services.users import create_user

AUTH = {"Authorization": "Bearer test-token"}
USER_PASSWORDS = {
    "oncall": "oncall-test-pass-123",
    "approver1": "approver1-test-pass-123",
    "approver2": "approver2-test-pass-123",
    "opsadmin": "dutyflow-test-pass-123",
}


# --------------------------------------------------------------------------- helpers


def seed_demo_users() -> None:
    with SessionLocal() as db:
        create_user(db, username="oncall", password=USER_PASSWORDS["oncall"], role="requester",
                    display_name="一线值班", password_iterations=100_000)
        create_user(db, username="approver1", password=USER_PASSWORDS["approver1"], role="approver",
                    display_name="审批人 A", password_iterations=100_000)
        create_user(db, username="approver2", password=USER_PASSWORDS["approver2"], role="approver",
                    display_name="审批人 B", password_iterations=100_000)
        db.commit()


def login_as(client, username: str, next_path: str = "/") -> None:
    response = client.post(
        "/login",
        data={"username": username, "password": USER_PASSWORDS[username], "next": next_path},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"] == next_path


_SEQ = {"n": 0}


def alert_payload(
    *,
    service: str = "market-query-svc",
    alertname: str = "HighLatency",
    severity: str = "critical",
) -> Dict[str, Any]:
    _SEQ["n"] += 1
    n = _SEQ["n"]
    return {
        "version": "4",
        "groupKey": f"alertname={alertname},service={service},run=m3-{n}",
        "status": "firing",
        "receiver": "dutyflow",
        "groupLabels": {"alertname": alertname, "service": service},
        "commonLabels": {"alertname": alertname, "service": service, "severity": severity},
        "commonAnnotations": {
            "summary": "行情查询接口 P99 延迟超过 800ms",
            "description": "M3 测试告警",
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
                "annotations": {"summary": "行情查询接口 P99 延迟超过 800ms"},
                "startsAt": "2026-12-24T01:00:00Z",
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus:9090/graph",
                "fingerprint": f"m3-{n:04d}-fingerprint",
            }
        ],
    }


def create_incident(client, **kwargs: Any) -> int:
    response = client.post("/api/v1/webhooks/alertmanager", json=alert_payload(**kwargs), headers=AUTH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "accepted" and body["duplicate"] is False
    return int(body["incident_id"])


def today_cst() -> str:
    return evaluate_change_window().effective_date


def override_today(mode: str, note: str = "M3 测试覆盖") -> str:
    day = today_cst()
    with SessionLocal() as db:
        set_override(db, effective_date=day, mode=mode, note=note, actor="user:opsadmin")
    return day


def plan_rollback(auth_client, incident_id: int) -> int:
    response = auth_client.post(
        f"/api/v1/incidents/{incident_id}/runbooks/rollback-market-query/plan"
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "planned"
    return int(body["id"])


def db_actions(incident_id: int | None = None) -> list:
    with SessionLocal() as db:
        stmt = select(AuditLog).order_by(AuditLog.id.asc())
        if incident_id is not None:
            stmt = stmt.where(AuditLog.incident_id == incident_id)
        return [row.action for row in db.execute(stmt).scalars().all()]


def db_events(incident_id: int) -> list:
    with SessionLocal() as db:
        rows = db.execute(
            select(IncidentEvent.event_type)
            .where(IncidentEvent.incident_id == incident_id)
            .order_by(IncidentEvent.id.asc())
        ).scalars().all()
        return list(rows)


# --------------------------------------------------------------------------- 1. auth gate


def test_anonymous_cannot_reach_m3_pages_or_api(client):
    for path in ("/runbooks", "/approvals", "/runbook-runs/1"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303, path
        assert response.headers["location"].startswith("/login?next="), path

    for path in (
        "/api/v1/runbooks",
        "/api/v1/runbooks/rollback-market-query",
        "/api/v1/runbook-runs",
        "/api/v1/runbook-runs/1",
        "/api/v1/config/change-window",
    ):
        response = client.get(path)
        assert response.status_code == 401, path
        assert response.json()["detail"] == "authentication required"

    assert client.post("/api/v1/incidents/1/runbooks/rollback-market-query/plan").status_code == 401
    assert client.post("/api/v1/runbook-runs/1/approve", json={}).status_code == 401
    assert client.put("/api/v1/config/change-window/override", json={"mode": "force_open"}).status_code == 401
    form = client.post(
        "/incidents/1/runbooks/rollback-market-query/plan", data={"x": "1"}, follow_redirects=False
    )
    assert form.status_code == 303
    assert form.headers["location"].startswith("/login?next=")


# --------------------------------------------------------------------------- 2. change window service


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def test_change_window_rules_and_override_service():
    # 2026-12-21 is a Monday; 2026-12-26 is a Saturday (CST).
    monday_1000_cst = _utc(2026, 12, 21, 2, 0)
    status = evaluate_change_window(now=monday_1000_cst)
    assert status.frozen is True
    assert status.reason_code == "trading_session"
    assert status.in_session is True and status.trading_day is True
    assert status.session_name == "上午交易时段 09:15–11:30"
    assert status.effective_date == "2026-12-21"

    # Session start is inclusive: 09:15 CST = 01:15 UTC.
    status = evaluate_change_window(now=_utc(2026, 12, 21, 1, 15))
    assert status.frozen is True and status.reason_code == "trading_session"
    # Session end is exclusive: 11:30 CST = 03:30 UTC -> off hours, not frozen.
    status = evaluate_change_window(now=_utc(2026, 12, 21, 3, 30))
    assert status.frozen is False
    assert status.reason_code == "off_hours"
    assert status.trading_day is True and status.in_session is False
    # Afternoon session: 13:00-15:00 CST = 05:00-07:00 UTC.
    assert evaluate_change_window(now=_utc(2026, 12, 21, 6, 0)).frozen is True
    assert evaluate_change_window(now=_utc(2026, 12, 21, 7, 0)).frozen is False

    # Weekend (non-trading day) is frozen by default.
    status = evaluate_change_window(now=_utc(2026, 12, 26, 2, 0))
    assert status.frozen is True
    assert status.reason_code == "weekend"
    assert status.trading_day is False
    assert status.label == "非交易日冻结"

    # Manual override wins over the session/weekend rules.
    with SessionLocal() as db:
        set_override(
            db,
            effective_date="2026-12-21",
            mode="force_open",
            note="调休开盘",
            actor="user:opsadmin",
            ip="10.0.0.1",
        )
        status = evaluate_change_window(db, now=_utc(2026, 12, 21, 2, 0))
        assert status.frozen is False
        assert status.reason_code == "override_open"
        assert status.override_mode == "force_open"
        assert status.override_note == "调休开盘"
        assert status.override_updated_by == "user:opsadmin"
        assert status.trading_day is True and status.in_session is True

        # force_frozen freezes a Saturday/non-trading day as well.
        set_override(db, effective_date="2026-12-26", mode="force_frozen", note="年末结算", actor="user:opsadmin")
        status = evaluate_change_window(db, now=_utc(2026, 12, 26, 2, 0))
        assert status.frozen is True and status.reason_code == "override_frozen"
        assert status.label == "全天冻结（人工覆盖）"

        # Invalid inputs raise ChangeWindowError and never touch the 14-day listing oddly.
        with pytest.raises(ChangeWindowError):
            set_override(db, effective_date="2026-12-21", mode="sometimes", actor="user:opsadmin")
        with pytest.raises(ChangeWindowError):
            set_override(db, effective_date="2026-13-40", mode="force_open", actor="user:opsadmin")
        with pytest.raises(ChangeWindowError):
            set_override(db, effective_date="2026-12-21", mode="force_open", note="x" * 256, actor="user:opsadmin")
        db.rollback()

        # Clearing removes the row and writes its own audit entry.
        assert clear_override(db, effective_date="2026-12-21", actor="user:opsadmin") is True
        assert clear_override(db, effective_date="2026-12-21", actor="user:opsadmin") is False
        assert db.get(FreezeOverride, __import__("datetime").date(2026, 12, 21)) is None
        status = evaluate_change_window(db, now=_utc(2026, 12, 21, 2, 0))
        assert status.frozen is True and status.reason_code == "trading_session"

    assert db_actions().count("config.change_window_override") == 2
    assert db_actions().count("config.change_window_clear") == 1


# --------------------------------------------------------------------------- 3. change window API


def test_change_window_api_roles_and_admin_override(client, auth_client):
    seed_demo_users()
    login_as(client, "oncall")
    before = client.get("/api/v1/config/change-window")
    assert before.status_code == 200, before.text
    body = before.json()
    assert body["effective_date"] == today_cst()
    assert set(body["sessions"][0]) == {"start", "end", "label"}

    # Requester / approver may read but not override.
    denied = client.put("/api/v1/config/change-window/override", json={"mode": "force_open"})
    assert denied.status_code == 403, denied.text
    assert denied.json()["detail"].startswith("forbidden_role:")
    login_as(client, "approver1")
    denied = client.put("/api/v1/config/change-window/override", json={"mode": "force_open"})
    assert denied.status_code == 403
    assert client.delete("/api/v1/config/change-window/override").status_code == 403

    # Admin (env account) can set an override for today CST and see it reflected.
    login_as(client, "opsadmin")
    today = today_cst()
    saved = auth_client.put(
        "/api/v1/config/change-window/override",
        json={"effective_date": today, "mode": "force_frozen", "note": "M3 测试冻结"},
    )
    assert saved.status_code == 200, saved.text
    payload = saved.json()
    assert payload["override"]["mode"] == "force_frozen"
    assert payload["override"]["effective_date"] == today
    assert payload["change_window"]["frozen"] is True
    assert payload["change_window"]["reason_code"] == "override_frozen"
    assert any(item["effective_date"] == today for item in payload["change_window"]["overrides"])

    bad = auth_client.put("/api/v1/config/change-window/override", json={"mode": "nope"})
    assert bad.status_code == 400
    assert bad.json()["detail"].startswith("invalid_override:")
    bad_date = auth_client.put(
        "/api/v1/config/change-window/override", json={"effective_date": "2026-02-30", "mode": "force_open"}
    )
    assert bad_date.status_code == 400

    # Switch the same day to force_open, then delete it.
    opened = auth_client.put(
        "/api/v1/config/change-window/override",
        json={"effective_date": today, "mode": "force_open", "note": "测试放行"},
    )
    assert opened.status_code == 200
    assert opened.json()["change_window"]["frozen"] is False
    assert opened.json()["change_window"]["reason_code"] == "override_open"
    deleted = auth_client.delete("/api/v1/config/change-window/override", params={"effective_date": today})
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["cleared"] is True
    assert deleted.json()["change_window"]["override_mode"] is None
    assert auth_client.delete("/api/v1/config/change-window/override", params={"effective_date": today}).json()["cleared"] is False

    assert db_actions().count("config.change_window_override") == 2
    assert db_actions().count("config.change_window_clear") == 1


# --------------------------------------------------------------------------- 4. library & API flow


def test_runbook_library_and_four_eyes_api_flow(client, auth_client):
    seed_demo_users()
    override_today("force_open")
    login_as(client, "oncall")

    library = client.get("/api/v1/runbooks")
    assert library.status_code == 200, library.text
    data = library.json()
    assert data["approval_quorum"] == 2
    assert data["approval_ttl_seconds"] == 1800
    names = {item["name"] for item in data["runbooks"]}
    assert names == {
        "rollback-market-query",
        "open-maintenance-page",
        "close-maintenance-page",
        "inspect-market-query",
    }
    rollback = next(item for item in data["runbooks"] if item["name"] == "rollback-market-query")
    assert rollback["risk"] == "high" and rollback["risk_label"] == "高风险"
    assert rollback["destructive"] is True and rollback["version"] == "1.0"
    assert len(rollback["steps"]) == 3 and len(rollback["verification"]) == 2 and len(rollback["rollback"]) == 1
    assert len(rollback["sha256"]) == 64
    assert client.get("/api/v1/runbooks/nope").status_code == 404
    assert client.get("/api/v1/runbooks/rollback-market-query").json()["title"] == "回滚行情查询服务到上一版本"

    incident_id = create_incident(client)
    planned = client.post(f"/api/v1/incidents/{incident_id}/runbooks/rollback-market-query/plan")
    assert planned.status_code == 201, planned.text
    run = planned.json()
    run_id = run["id"]
    assert run["status"] == "planned" and run["status_label"] == "已生成计划"
    assert run["runbook_name"] == "rollback-market-query"
    assert run["run_no"].startswith("RB-")
    assert run["quorum"] == 2 and run["approved_count"] == 0
    assert run["plan"]["mode"] == "dry-run"
    assert [step["id"] for step in run["plan"]["steps"]] == ["s1", "s2", "s3"]
    assert [step["action"] for step in run["plan"]["steps"]] == ["k8s.get_rollout", "k8s.rollout_undo", "http.check"]
    assert run["plan"]["steps"][1]["dry_run"]["would_change"] is True
    assert run["plan"]["steps"][0]["dry_run"]["would_change"] is False
    assert run["can"]["request_approval"] is True
    assert run["can"]["approve"] is False and run["can"]["execute"] is False
    assert run["snapshot"]["name"] == "rollback-market-query"
    assert run["snapshot_sha256"] == rollback["sha256"]

    # Requester cannot approve (role gate even before the four-eyes check).
    forbidden = client.post(f"/api/v1/runbook-runs/{run_id}/approve", json={"note": "x"})
    assert forbidden.status_code == 403, forbidden.text
    assert forbidden.json()["detail"].startswith("forbidden_role:")

    # Submit for approval.
    requested = client.post(
        f"/api/v1/runbook-runs/{run_id}/request-approval",
        json={"note": "  P99 持续超过 800ms，先回滚观察  "},
    )
    assert requested.status_code == 200, requested.text
    run = requested.json()
    assert run["status"] == "pending_approval"
    assert run["requested_by"] == "user:oncall"
    assert run["approval_expires_at"] is not None
    assert run["break_glass"] is False and run["break_glass_reason"] is None
    assert run["can"]["request_approval"] is False
    # Submitting twice is rejected.
    again = client.post(f"/api/v1/runbook-runs/{run_id}/request-approval", json={})
    assert again.status_code == 409 and again.json()["detail"].startswith("already_requested:")

    # Four-eyes: the requester cannot approve their own run.
    login_as(client, "approver1")
    pending = client.get(f"/api/v1/runbook-runs/{run_id}")
    assert pending.status_code == 200, pending.text
    assert pending.json()["can"]["approve"] is True
    owner_try = client.post(f"/api/v1/runbook-runs/{run_id}/approve", json={"note": "self"})
    assert owner_try.status_code == 200  # approver1 is not the owner
    first = owner_try.json()
    assert first["status"] == "pending_approval"
    assert first["approved_count"] == 1
    assert first["approvals"][0]["approver"] == "user:approver1"
    assert first["approvals"][0]["note"] == "self"
    assert first["can"]["approve"] is False  # already voted
    duplicate = client.post(f"/api/v1/runbook-runs/{run_id}/approve", json={"note": "again"})
    assert duplicate.status_code == 409 and duplicate.json()["detail"].startswith("duplicate_approval:")
    assert client.get(f"/api/v1/runbook-runs/{run_id}").json()["approved_count"] == 1

    # Second approver reaches quorum.
    login_as(client, "approver2")
    second = client.post(f"/api/v1/runbook-runs/{run_id}/approve", json={"note": "已核对影响范围，同意"})
    assert second.status_code == 200, second.text
    run = second.json()
    assert run["status"] == "approved" and run["status_label"] == "已通过"
    assert run["approved_count"] == 2 and run["pending_approvals"] == 0
    assert run["approved_at"] is not None and run["execution_expires_at"] is not None
    assert run["can"]["execute"] is False  # approver cannot request execution
    late_vote = client.post(f"/api/v1/runbook-runs/{run_id}/approve", json={})
    assert late_vote.status_code == 409

    # Execute request: requester only, and idempotency is enforced by state.
    login_as(client, "oncall")
    executed = client.post(f"/api/v1/runbook-runs/{run_id}/execute", json={"note": "按计划发起执行"})
    assert executed.status_code == 200, executed.text
    run = executed.json()
    assert run["status"] == "execution_requested" and run["status_label"] == "已请求执行"
    assert run["execution_requested_by"] == "user:oncall"
    assert run["execution_note"] == "按计划发起执行"
    dup_execute = client.post(f"/api/v1/runbook-runs/{run_id}/execute", json={})
    assert dup_execute.status_code == 409 and dup_execute.json()["detail"].startswith("approval_required:")

    # Incident timeline + audit chain capture the whole lifecycle.
    assert db_events(incident_id) == [
        "incident_created",
        "alert_received",
        "runbook_planned",
        "runbook_approval_requested",
        "runbook_approval_recorded",
        "runbook_approved",
        "runbook_execution_requested",
    ]
    incident = client.get(f"/api/v1/incidents/{incident_id}").json()
    incident_actions = [row["action"] for row in incident["audit"]]
    assert incident_actions == [
        "incident.created",
        "runbook.planned",
        "approval.requested",
        "approval.approved",
        "approval.approved",
        "runbook.execution_requested",
    ]
    runs = client.get("/api/v1/runbook-runs", params={"incident_id": incident_id}).json()
    assert runs["count"] == 1 and runs["runs"][0]["id"] == run_id
    verify = client.get("/api/v1/audit/verify").json()
    assert verify["valid"] is True
    assert verify["entries"] == len(db_actions())


# --------------------------------------------------------------------------- 5. freeze / break-glass / reject


def test_freeze_break_glass_reject_and_execute_guards(client, auth_client):
    seed_demo_users()
    override_today("force_frozen")
    login_as(client, "oncall")
    incident_id = create_incident(client)

    # Pull the override state through the page-facing API first.
    window = client.get("/api/v1/config/change-window").json()
    assert window["frozen"] is True
    assert window["reason_code"] == "override_frozen"

    # Destructive runbook: submitting in a frozen window requires a break-glass reason.
    run_id = plan_rollback(auth_client, incident_id)
    login_as(client, "oncall")
    blocked = client.post(f"/api/v1/runbook-runs/{run_id}/request-approval", json={"note": "尝试直接提交"})
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"].startswith("break_glass_reason_required:")

    # RunbookError from the service layer agrees.
    with SessionLocal() as db:
        with pytest.raises(RunbookError) as excinfo:
            request_approval(db, run_id=run_id, actor="user:oncall")
        assert excinfo.value.code == "break_glass_reason_required"
        assert excinfo.value.http_status == 409
        db.rollback()

    with_reason = client.post(
        f"/api/v1/runbook-runs/{run_id}/request-approval",
        json={"note": "行情延迟扩大", "break_glass_reason": "行情延迟持续扩大，已获值班负责人授权"},
    )
    assert with_reason.status_code == 200, with_reason.text
    run = with_reason.json()
    assert run["status"] == "pending_approval"
    assert run["break_glass"] is True
    assert run["break_glass_reason"] == "行情延迟持续扩大，已获值班负责人授权"

    # Approver rejects: run is terminal and can no longer be executed.
    login_as(client, "approver1")
    rejected = client.post(f"/api/v1/runbook-runs/{run_id}/reject", json={"note": "影响范围超出当前事故等级，改为只读排查"})
    assert rejected.status_code == 200, rejected.text
    run = rejected.json()
    assert run["status"] == "rejected" and run["status_label"] == "已驳回"
    assert run["rejected_by"] == "user:approver1"
    assert run["reject_reason"] == "影响范围超出当前事故等级，改为只读排查"
    assert run["rejected_at"] is not None
    assert run["can"]["approve"] is False and run["can"]["execute"] is False
    assert client.post(f"/api/v1/runbook-runs/{run_id}/approve", json={}).status_code == 409
    assert client.post(f"/api/v1/runbook-runs/{run_id}/reject", json={}).status_code == 409

    login_as(client, "oncall")
    after_reject = client.post(f"/api/v1/runbook-runs/{run_id}/execute", json={})
    assert after_reject.status_code == 409 and after_reject.json()["detail"].startswith("approval_required:")

    # Non-destructive inspect runbook skips the freeze requirement and can execute while frozen.
    inspect = client.post(f"/api/v1/incidents/{incident_id}/runbooks/inspect-market-query/plan")
    assert inspect.status_code == 201, inspect.text
    inspect_run = inspect.json()
    inspect_id = inspect_run["id"]
    assert inspect_run["destructive"] is False and inspect_run["risk"] == "low"
    requested = client.post(f"/api/v1/runbook-runs/{inspect_id}/request-approval", json={"note": "只读排查"})
    assert requested.status_code == 200, requested.text
    assert requested.json()["break_glass"] is False
    login_as(client, "approver1")
    assert client.post(f"/api/v1/runbook-runs/{inspect_id}/approve", json={}).status_code == 200
    login_as(client, "approver2")
    assert client.post(f"/api/v1/runbook-runs/{inspect_id}/approve", json={}).status_code == 200
    login_as(client, "oncall")
    executed = client.post(f"/api/v1/runbook-runs/{inspect_id}/execute", json={"note": "开始只读排查"})
    assert executed.status_code == 200, executed.text
    assert executed.json()["status"] == "execution_requested"

    # A non-break-glass destructive plan approved in an open window is blocked if the
    # window later turns frozen, and unblocked again when it reopens.
    override_today("force_open")
    second_incident = create_incident(client)
    run2_id = plan_rollback(auth_client, second_incident)
    login_as(client, "oncall")
    assert client.post(f"/api/v1/runbook-runs/{run2_id}/request-approval", json={}).status_code == 200
    login_as(client, "approver1")
    assert client.post(f"/api/v1/runbook-runs/{run2_id}/approve", json={}).status_code == 200
    login_as(client, "approver2")
    approved = client.post(f"/api/v1/runbook-runs/{run2_id}/approve", json={})
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert approved.json()["break_glass"] is False

    override_today("force_frozen")
    login_as(client, "oncall")
    frozen_exec = client.post(f"/api/v1/runbook-runs/{run2_id}/execute", json={})
    assert frozen_exec.status_code == 409, frozen_exec.text
    assert frozen_exec.json()["detail"].startswith("freeze_blocked:")
    assert db_actions(second_incident).count("runbook.execution_requested") == 0

    override_today("force_open")
    reopened = client.post(f"/api/v1/runbook-runs/{run2_id}/execute", json={"note": "解冻后执行"})
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["status"] == "execution_requested"

    # Audit chain and timeline for the rejected run reflect the freeze and rejection.
    actions = db_actions(incident_id)
    # Two plans live on this incident: the rejected rollback and the approved read-only inspect.
    assert actions.count("approval.requested") == 2
    assert actions.count("approval.rejected") == 1
    assert actions.count("approval.approved") == 2
    assert actions.count("runbook.execution_requested") == 1
    assert db_events(incident_id).count("runbook_rejected") == 1
    assert client.get("/api/v1/audit/verify").json()["valid"] is True


# --------------------------------------------------------------------------- 6. expiry (service, injected clock)


def test_approval_and_execution_windows_expire(client):
    seed_demo_users()
    t0 = datetime(2026, 12, 21, 4, 0, tzinfo=timezone.utc)  # Monday 12:00 CST
    with SessionLocal() as db:
        set_override(db, effective_date="2026-12-21", mode="force_open", note="expiry test", actor="user:opsadmin")

    incident_id = create_incident(client)

    # --- approval window: 30 minutes
    with SessionLocal() as db:
        run = plan_run(db, incident_id=incident_id, runbook_name="rollback-market-query", actor="user:oncall", now=t0)
        request_approval(db, run_id=run.id, actor="user:oncall", note="提交", now=t0)
        stored = db.get(RunbookRun, run.id)
        assert stored.approval_expires_at == datetime(2026, 12, 21, 4, 30)
        assert stored.execution_expires_at is None

        with pytest.raises(RunbookError) as excinfo:
            approve_run(db, run_id=run.id, actor="user:approver1", now=t0 + timedelta(minutes=31))
        assert excinfo.value.code == "approval_expired"
        assert excinfo.value.http_status == 409
        db.expire_all()
        expired = db.get(RunbookRun, run.id)
        assert expired.status == "expired"
        assert expired.expired_at is not None
        actions = [a for (a,) in db.execute(select(AuditLog.action).where(AuditLog.incident_id == incident_id)).all()]
        assert actions.count("runbook.expired") == 1
        events = [e for (e,) in db.execute(select(IncidentEvent.event_type).where(IncidentEvent.incident_id == incident_id)).all()]
        assert events.count("runbook_expired") == 1
        # A later approval attempt cannot revive an expired plan.
        with pytest.raises(RunbookError) as late:
            approve_run(db, run_id=run.id, actor="user:approver2", now=t0 + timedelta(minutes=32))
        assert late.value.code in ("approval_expired", "not_pending_approval")
        db.rollback()

    # --- execution window: starts when quorum is reached, 30 minutes
    with SessionLocal() as db:
        run = plan_run(db, incident_id=incident_id, runbook_name="rollback-market-query", actor="user:oncall", now=t0)
        request_approval(db, run_id=run.id, actor="user:oncall", note="提交", now=t0)
        approve_run(db, run_id=run.id, actor="user:approver1", now=t0 + timedelta(minutes=29))
        stored = db.get(RunbookRun, run.id)
        assert stored.status == "pending_approval"  # still inside the approval window
        approved = approve_run(db, run_id=run.id, actor="user:approver2", now=t0 + timedelta(minutes=29))
        assert approved.status == "approved"
        assert approved.approved_at == datetime(2026, 12, 21, 4, 29)
        assert approved.execution_expires_at == datetime(2026, 12, 21, 4, 59)

        with pytest.raises(RunbookError) as excinfo:
            execute_run(db, run_id=run.id, actor="user:oncall", now=t0 + timedelta(minutes=61))
        assert excinfo.value.code == "approval_expired"
        db.expire_all()
        expired = db.get(RunbookRun, run.id)
        assert expired.status == "expired"
        payload = db.execute(
            select(AuditLog.payload_json).where(
                AuditLog.incident_id == incident_id, AuditLog.action == "runbook.expired"
            ).order_by(AuditLog.id.desc())
        ).scalars().first()
        assert payload["phase"] == "execution"


# --------------------------------------------------------------------------- 7. guards: snapshot / preconditions / roles


def test_snapshot_tamper_preconditions_and_role_guards(client, auth_client):
    seed_demo_users()
    override_today("force_open")
    login_as(client, "oncall")
    incident_id = create_incident(client)

    # Approvers cannot plan or request execution; bad targets are clean 404/409.
    login_as(client, "approver1")
    forbidden = client.post(f"/api/v1/incidents/{incident_id}/runbooks/rollback-market-query/plan")
    assert forbidden.status_code == 403, forbidden.text
    assert forbidden.json()["detail"].startswith("forbidden_role:")

    login_as(client, "oncall")
    assert client.post("/api/v1/incidents/999999/runbooks/rollback-market-query/plan").status_code == 404
    assert client.post(f"/api/v1/incidents/{incident_id}/runbooks/does-not-exist/plan").status_code == 404

    # Snapshot tampering is detected before approval.
    run_id = plan_rollback(auth_client, incident_id)
    with SessionLocal() as db:
        run = db.get(RunbookRun, run_id)
        run.snapshot_sha256 = "0" * 64
        db.commit()
    login_as(client, "oncall")
    tampered = client.post(f"/api/v1/runbook-runs/{run_id}/request-approval", json={})
    assert tampered.status_code == 409, tampered.text
    assert tampered.json()["detail"].startswith("runbook_changed:")
    with SessionLocal() as db:
        assert db.get(RunbookRun, run_id).status == "planned"

    # Self-approval is forbidden even for a user whose role can approve (admin).
    login_as(client, "opsadmin")
    admin_run = plan_rollback(auth_client, incident_id)
    assert auth_client.post(f"/api/v1/runbook-runs/{admin_run}/request-approval", json={}).status_code == 200
    self_vote = auth_client.post(f"/api/v1/runbook-runs/{admin_run}/approve", json={})
    assert self_vote.status_code == 403, self_vote.text
    assert self_vote.json()["detail"].startswith("self_approval_forbidden:")

    # Resolving the incident fails the incident_not_resolved precondition.
    login_as(client, "oncall")
    resolved_incident = create_incident(client)
    assert client.post(f"/api/v1/incidents/{resolved_incident}/acknowledge", json={}).status_code == 200
    assert client.post(f"/api/v1/incidents/{resolved_incident}/resolve", json={}).status_code == 200
    blocked = client.post(f"/api/v1/incidents/{resolved_incident}/runbooks/rollback-market-query/plan")
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"].startswith("precondition_failed:")
    assert "事故尚未恢复" in blocked.json()["detail"]
    inspect_blocked = client.post(f"/api/v1/incidents/{resolved_incident}/runbooks/inspect-market-query/plan")
    assert inspect_blocked.status_code == 409
    assert inspect_blocked.json()["detail"].startswith("precondition_failed:")

    # Wrong service fails service_in even while the incident is open.
    other_incident = create_incident(client, service="payment-gateway")
    wrong_service = client.post(f"/api/v1/incidents/{other_incident}/runbooks/rollback-market-query/plan")
    assert wrong_service.status_code == 409, wrong_service.text
    assert wrong_service.json()["detail"].startswith("precondition_failed:")
    assert "仅处理 market-query-svc 的事故" in wrong_service.json()["detail"]

    # Restarting the whole flow as requester/approver through the form endpoints works
    # (covered in the page test); here verify a missing run yields API 404 and page 404.
    assert client.get("/api/v1/runbook-runs/999999").status_code == 404
    page_missing = client.get("/runbook-runs/999999", headers={"accept": "text/html"})
    assert page_missing.status_code == 404
    assert "页面不存在" in page_missing.text


# --------------------------------------------------------------------------- 8. pages and forms


def test_pages_render_by_role_and_form_workflow(client, auth_client):
    seed_demo_users()
    override_today("force_frozen")
    login_as(client, "oncall")
    incident_id = create_incident(client)

    # Incident page for the requester: runbook cards + plan form.
    page = client.get(f"/incidents/{incident_id}")
    assert page.status_code == 200
    html = page.text
    assert "可执行预案" in html
    assert "回滚行情查询服务到上一版本" in html
    assert f'action="/incidents/{incident_id}/runbooks/rollback-market-query/plan"' in html
    assert "生成处置计划" in html
    assert "全天冻结（人工覆盖）" in html
    assert "四眼审批" in html
    # Approver cannot plan from the incident page.
    login_as(client, "approver1")
    approver_page = client.get(f"/incidents/{incident_id}")
    assert approver_page.status_code == 200
    assert "当前角色（审批人）无生成计划权限" in approver_page.text
    assert f'action="/incidents/{incident_id}/runbooks/rollback-market-query/plan"' not in approver_page.text

    # Form flow: plan -> (frozen) submit without break-glass -> error banner -> with reason.
    login_as(client, "oncall")
    submit = client.post(
        f"/incidents/{incident_id}/runbooks/rollback-market-query/plan",
        data={"x": "1"},
        follow_redirects=False,
    )
    assert submit.status_code == 303
    location = submit.headers["location"]
    assert location.startswith("/runbook-runs/") and "notice=plan_created" in location
    run_id = int(location.split("/runbook-runs/")[1].split("?")[0])

    run_page = client.get(f"/runbook-runs/{run_id}")
    assert run_page.status_code == 200
    assert "提交四眼审批" in run_page.text
    assert f'action="/runbook-runs/{run_id}/request-approval"' in run_page.text
    assert "当前操作者" in run_page.text

    blocked = client.post(
        f"/runbook-runs/{run_id}/request-approval",
        data={"note": "直接提交"},
        follow_redirects=False,
    )
    assert blocked.status_code == 303
    assert "notice=break_glass_reason_required" in blocked.headers["location"]
    blocked_page = client.get(blocked.headers["location"])
    assert "break-glass" in blocked_page.text.lower()
    with SessionLocal() as db:
        assert db.get(RunbookRun, run_id).status == "planned"

    requested = client.post(
        f"/runbook-runs/{run_id}/request-approval",
        data={"note": "行情延迟扩大", "break_glass_reason": "行情延迟持续扩大，已获值班负责人授权"},
        follow_redirects=False,
    )
    assert requested.status_code == 303
    assert "notice=break_glass" in requested.headers["location"]
    pending_page = client.get(requested.headers["location"])
    assert "BREAK-GLASS 放行申请" in pending_page.text
    assert "行情延迟持续扩大，已获值班负责人授权" in pending_page.text

    # Owner cannot approve from the page; approvers see the vote forms.
    assert "四眼原则：发起人不能自审" in pending_page.text
    assert f'action="/runbook-runs/{run_id}/approve"' not in pending_page.text
    login_as(client, "approver1")
    approver_run = client.get(f"/runbook-runs/{run_id}")
    assert approver_run.status_code == 200
    assert "等待审批人投票" in approver_run.text
    assert f'action="/runbook-runs/{run_id}/approve"' in approver_run.text
    assert f'action="/runbook-runs/{run_id}/reject"' in approver_run.text
    assert "通过审批" in approver_run.text and "驳回计划" in approver_run.text

    # Approvals queue by role.
    approvals = client.get("/approvals")
    assert approvals.status_code == 200
    assert "审批队列" in approvals.text and "等待审批" in approvals.text
    assert "进入审批" in approvals.text
    assert "变更冻结窗口" in approvals.text
    assert "全天冻结（人工覆盖）" in approvals.text
    assert "仅管理员可设置冻结覆盖" in approvals.text
    assert 'action="/runbooks/change-window/override"' not in approvals.text

    login_as(client, "oncall")
    requester_approvals = client.get("/approvals")
    assert requester_approvals.status_code == 200
    # The requester is the plan owner, so the queue explains the four-eyes rule instead.
    assert "你是发起人，按四眼原则不能自审" in requester_approvals.text
    assert "进入审批" not in requester_approvals.text

    # Approve via form -> notice; second approver -> approved; execute via form.
    login_as(client, "approver1")
    vote1 = client.post(f"/runbook-runs/{run_id}/approve", data={"note": "同意回滚"}, follow_redirects=False)
    assert vote1.status_code == 303
    assert "notice=approval_recorded" in vote1.headers["location"]
    vote1_page = client.get(vote1.headers["location"])
    assert "你已完成投票" in vote1_page.text
    assert f'action="/runbook-runs/{run_id}/approve"' not in vote1_page.text

    login_as(client, "approver2")
    vote2 = client.post(f"/runbook-runs/{run_id}/approve", data={"note": "同意"}, follow_redirects=False)
    assert vote2.status_code == 303
    assert "notice=runbook_approved" in vote2.headers["location"]
    approved_page = client.get(vote2.headers["location"])
    assert "审批已通过，发起执行请求" in approved_page.text
    assert "已通过" in approved_page.text

    # Approver cannot execute: approver2 only sees the permission hint, no execute form.
    assert "当前角色无执行请求权限" in approved_page.text
    assert f'action="/runbook-runs/{run_id}/execute"' not in approved_page.text
    login_as(client, "oncall")
    run_after = client.get(f"/runbook-runs/{run_id}")
    assert "审批已通过，发起执行请求" in run_after.text
    assert f'action="/runbook-runs/{run_id}/execute"' in run_after.text
    # force_frozen is still active, but this plan carries break-glass, so execute is allowed.
    execute = client.post(f"/runbook-runs/{run_id}/execute", data={"note": "按计划执行"}, follow_redirects=False)
    assert execute.status_code == 303
    assert "notice=execution_requested" in execute.headers["location"]
    done_page = client.get(execute.headers["location"])
    assert "执行请求已记录" in done_page.text and "等待执行器" in done_page.text
    with SessionLocal() as db:
        stored = db.get(RunbookRun, run_id)
        assert stored.status == "execution_requested"
        assert stored.break_glass is True
        run_no_value = stored.run_no

    # Runbooks library page.
    library = client.get("/runbooks")
    assert library.status_code == 200
    assert "处置预案库" in library.text
    assert "回滚行情查询服务到上一版本" in library.text
    assert "只读排查行情查询服务" in library.text
    assert run_no_value in library.text

    # Admin sees the override form on the approvals page and can submit it.
    login_as(client, "opsadmin")
    admin_page = auth_client.get("/approvals")
    assert admin_page.status_code == 200
    assert 'action="/runbooks/change-window/override"' in admin_page.text
    assert "写入冻结覆盖" in admin_page.text
    today = today_cst()
    saved = auth_client.post(
        "/runbooks/change-window/override",
        data={"effective_date": today, "mode": "force_open", "note": "管理员放行"},
        follow_redirects=False,
    )
    assert saved.status_code == 303 and "notice=override_saved" in saved.headers["location"]
    saved_page = auth_client.get(saved.headers["location"])
    assert "不冻结（人工覆盖）" in saved_page.text
    assert "管理员放行" in saved_page.text
    cleared = auth_client.post(
        "/runbooks/change-window/clear",
        data={"effective_date": today},
        follow_redirects=False,
    )
    assert cleared.status_code == 303 and "notice=override_cleared" in cleared.headers["location"]
    cleared_again = auth_client.post(
        "/runbooks/change-window/clear",
        data={"effective_date": today},
        follow_redirects=False,
    )
    assert "notice=override_missing" in cleared_again.headers["location"]

    # Non-admin override form submission is rejected with the notice, not a 500.
    login_as(client, "oncall")
    forbidden_form = client.post(
        "/runbooks/change-window/override",
        data={"effective_date": today, "mode": "force_open"},
        follow_redirects=False,
    )
    assert forbidden_form.status_code == 303 and "notice=forbidden_role" in forbidden_form.headers["location"]
    assert "当前角色无权执行该操作" in client.get(forbidden_form.headers["location"]).text


def test_expiry_notice_on_page(client, auth_client):
    """A pending plan whose approval window elapsed is shown as expired and cannot be approved."""
    seed_demo_users()
    override_today("force_frozen")
    login_as(client, "oncall")
    incident_id = create_incident(client)
    run_id = plan_rollback(auth_client, incident_id)
    login_as(client, "oncall")
    requested = client.post(
        f"/runbook-runs/{run_id}/request-approval",
        data={"note": "冻结期提交", "break_glass_reason": "紧急止损"},
        follow_redirects=False,
    )
    assert "notice=break_glass" in requested.headers["location"]

    # Backdate the deadline, then hit a page/API that sweeps stale runs.
    with SessionLocal() as db:
        run = db.get(RunbookRun, run_id)
        run.approval_expires_at = datetime(2026, 1, 1, 0, 0)
        db.commit()

    login_as(client, "approver1")
    page = client.get(f"/runbook-runs/{run_id}")
    assert page.status_code == 200
    assert "计划已过期" in page.text
    assert f'action="/runbook-runs/{run_id}/approve"' not in page.text
    api = client.get(f"/api/v1/runbook-runs/{run_id}")
    assert api.status_code == 200
    body = api.json()
    assert body["status"] == "expired" and body["status_label"] == "已过期"
    assert body["can"]["approve"] is False
    with SessionLocal() as db:
        assert db.get(RunbookRun, run_id).status == "expired"
        # 同一事务内查询：M4 起 SQLite 使用 BEGIN IMMEDIATE，持有写事务时不能再开第二个会话。
        actions = [
            row.action
            for row in db.execute(
                select(AuditLog).where(AuditLog.incident_id == incident_id).order_by(AuditLog.id.asc())
            ).scalars()
        ]
    assert actions.count("runbook.expired") == 1
    stale_vote = client.post(f"/api/v1/runbook-runs/{run_id}/approve", json={})
    assert stale_vote.status_code == 409


# --------------------------------------------------------------------------- 9. plan body compatibility


def test_plan_api_accepts_empty_json_body(client, auth_client):
    """POST /plan 的路径已带 runbook_name，请求体应为可选；显式发送 `{}` 也必须成功（M4 smoke 即如此调用）。"""
    seed_demo_users()
    override_today("force_open")
    login_as(client, "oncall")
    incident_id = create_incident(client)
    planned = client.post(
        f"/api/v1/incidents/{incident_id}/runbooks/rollback-market-query/plan", json={}
    )
    assert planned.status_code == 201, planned.text
    run = planned.json()
    assert run["status"] == "planned" and run["runbook_name"] == "rollback-market-query"
    # 未知字段仍不应被接受（extra 校验保留在其它请求体上；plan 不声明 body，忽略未知字段）。
    assert client.get(f"/api/v1/runbook-runs/{run['id']}").status_code == 200
