"""M4 执行引擎与 worker 测试：真实执行回写、验证失败自动回滚、并发领取、中断回收、过期与页面/API 契约。

不依赖 K8s / Redis / 网络：用 FakeExecutors 注入执行后端；锁用 LOCK_BACKEND=memory（conftest）。
"""
from __future__ import annotations

import threading
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional

import pytest
from sqlalchemy import delete, select

from app.audit import (
    AuditChainIntegrityError,
    append_audit,
    verify_audit_chain,
)
from app.db import SessionLocal
from app.executors import worker as worker_mod
from app.executors.base import ExecutorError, Executors
from app.executors.locks import release_run_lock
from app.models import (
    AuditChainState,
    AuditLog,
    IncidentEvent,
    RunbookApproval,
    RunbookRun,
    RunbookRunStep,
)
from app.services.change_window import evaluate_change_window, set_override
from app.services.runbook_workflow import (
    RunbookError,
    approve_run,
    execute_run,
)
from app.services.users import create_user
from app.timeutil import utcnow

AUTH = {"Authorization": "Bearer test-token"}
USER_PASSWORDS = {
    "oncall": "oncall-test-pass-123",
    "approver1": "approver1-test-pass-123",
    "approver2": "approver2-test-pass-123",
    "opsadmin": "dutyflow-test-pass-123",
}
_SEQ = {"n": 0}


# --------------------------------------------------------------------------- fakes


class FakeK8s:
    def __init__(self, *, current_revision: int = 3) -> None:
        self.calls: List[tuple] = []
        self.revision = current_revision

    def get_rollout(self, *, namespace: str, deployment: str) -> Dict[str, Any]:
        self.calls.append(("get_rollout", namespace, deployment))
        return {
            "namespace": namespace,
            "deployment": deployment,
            "revision": self.revision,
            "ready": True,
            "replicas": 1,
            "ready_replicas": 1,
            "available_replicas": 1,
            "app_version": "v1-good",
            "image": "dutyflow-market-query-svc:local",
            "default_latency_ms": 0,
        }

    def rollout_undo(
        self,
        *,
        namespace: str,
        deployment: str,
        to_revision: str = "previous",
        wait_ready: bool = True,
        wait_timeout_seconds: int = 30,
    ) -> Dict[str, Any]:
        self.calls.append(("rollout_undo", namespace, deployment, to_revision))
        from_revision = self.revision
        target = from_revision - 1 if to_revision == "previous" else int(to_revision)
        self.revision = from_revision + 1
        return {
            "namespace": namespace,
            "deployment": deployment,
            "from_revision": from_revision,
            "to_revision": target,
            "new_revision": self.revision,
            "ready": True,
            "replicas": 1,
            "ready_replicas": 1,
            "available_replicas": 1,
            "app_version": "v1-good",
            "image": "dutyflow-market-query-svc:local",
            "waited_seconds": 0.2,
        }


class FakeNginx:
    def __init__(self, *, fail_enable: bool = False, fail_disable: bool = False) -> None:
        self.calls: List[tuple] = []
        self.fail_enable = fail_enable
        self.fail_disable = fail_disable

    def enable_maintenance(self, *, upstream: str, message: Optional[str] = None) -> Dict[str, Any]:
        self.calls.append(("enable", upstream, message))
        if self.fail_enable:
            raise ExecutorError("nginx_patch_failed", "patch ConfigMap 失败：connection refused")
        return {
            "mode": "maintenance",
            "upstream": upstream,
            "expected_status": 503,
            "configmap": "dutyflow/market-entry-conf",
            "message": message or "",
        }

    def disable_maintenance(self, *, upstream: str) -> Dict[str, Any]:
        self.calls.append(("disable", upstream))
        if self.fail_disable:
            raise ExecutorError("nginx_patch_failed", "patch ConfigMap 失败：connection refused")
        return {
            "mode": "normal",
            "upstream": upstream,
            "expected_status": 200,
            "configmap": "dutyflow/market-entry-conf",
        }


def _http_result(
    url: str,
    *,
    expect_status: int,
    max_duration_ms: Optional[int],
    status: int = 200,
    duration_ms: int = 20,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    ok = error is None and status == expect_status and (max_duration_ms is None or duration_ms <= max_duration_ms)
    sample = {
        "attempt": 1,
        "status": None if error else status,
        "duration_ms": duration_ms,
        "ok": ok,
        "error": error,
    }
    return {
        "ok": ok,
        "target": url,
        "expect_status": expect_status,
        "max_duration_ms": max_duration_ms,
        "attempts": 1,
        "status": None if error else status,
        "duration_ms": duration_ms,
        "error": error,
        "samples": [sample],
        "elapsed_ms": duration_ms,
    }


def _slow_http_result(
    url: str,
    *,
    expect_status: int,
    max_duration_ms: Optional[int],
    attempts: int,
    duration_ms: int = 1500,
    status: int = 200,
) -> Dict[str, Any]:
    samples = [
        {"attempt": i, "status": status, "duration_ms": duration_ms, "ok": False, "error": None}
        for i in range(1, attempts + 1)
    ]
    return {
        "ok": False,
        "target": url,
        "expect_status": expect_status,
        "max_duration_ms": max_duration_ms,
        "attempts": attempts,
        "status": status,
        "duration_ms": duration_ms,
        "error": None,
        "samples": samples,
        "elapsed_ms": duration_ms * attempts,
    }


class FakeHttp:
    def __init__(self, handler: Callable[..., Dict[str, Any]]) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.handler = handler

    def __call__(
        self,
        *,
        url: str,
        expect_status: int = 200,
        max_duration_ms: Optional[int] = None,
        attempts: int = 1,
        interval_ms: int = 500,
    ) -> Dict[str, Any]:
        call = {
            "url": url,
            "expect_status": expect_status,
            "max_duration_ms": max_duration_ms,
            "attempts": attempts,
            "interval_ms": interval_ms,
        }
        self.calls.append(call)
        return self.handler(url, expect_status, max_duration_ms, attempts)


def ok_handler(url: str, expect_status: int, max_duration_ms: Optional[int], attempts: int) -> Dict[str, Any]:
    if "/quote" in url:
        return _http_result(url, expect_status=expect_status, max_duration_ms=max_duration_ms, status=200, duration_ms=120)
    return _http_result(url, expect_status=expect_status, max_duration_ms=max_duration_ms, status=200, duration_ms=18)


def slow_quote_handler(url: str, expect_status: int, max_duration_ms: Optional[int], attempts: int) -> Dict[str, Any]:
    if "/quote" in url:
        return _slow_http_result(url, expect_status=expect_status, max_duration_ms=max_duration_ms, attempts=attempts)
    return _http_result(url, expect_status=expect_status, max_duration_ms=max_duration_ms, status=200, duration_ms=18)


def failing_health_handler(url: str, expect_status: int, max_duration_ms: Optional[int], attempts: int) -> Dict[str, Any]:
    if url.endswith("/healthz"):
        return _http_result(url, expect_status=expect_status, max_duration_ms=max_duration_ms, status=500, duration_ms=8)
    return _http_result(url, expect_status=expect_status, max_duration_ms=max_duration_ms, status=200, duration_ms=50)


def fake_executors(
    handler: Callable[..., Dict[str, Any]] = ok_handler,
    *,
    fail_enable: bool = False,
    fail_disable: bool = False,
) -> Executors:
    return Executors(k8s=FakeK8s(), nginx=FakeNginx(fail_enable=fail_enable, fail_disable=fail_disable), http=FakeHttp(handler))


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


def override_today(mode: str, note: str = "M4 测试覆盖") -> str:
    day = evaluate_change_window().effective_date
    with SessionLocal() as db:
        set_override(db, effective_date=day, mode=mode, note=note, actor="user:opsadmin")
    return day


def alert_payload() -> Dict[str, Any]:
    _SEQ["n"] += 1
    n = _SEQ["n"]
    return {
        "version": "4",
        "groupKey": f"alertname=HighLatency,service=market-query-svc,run=m4-{n}",
        "status": "firing",
        "receiver": "dutyflow",
        "groupLabels": {"alertname": "HighLatency", "service": "market-query-svc"},
        "commonLabels": {"alertname": "HighLatency", "service": "market-query-svc", "severity": "critical"},
        "commonAnnotations": {
            "summary": "行情查询接口 P99 延迟超过 800ms",
            "description": "M4 测试告警",
        },
        "externalURL": "http://alertmanager:9093",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "HighLatency",
                    "service": "market-query-svc",
                    "severity": "critical",
                    "instance": "market-query-svc-7d9c:9102",
                },
                "annotations": {"summary": "行情查询接口 P99 延迟超过 800ms"},
                "startsAt": "2026-12-25T01:00:00Z",
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus:9090/graph",
                "fingerprint": f"m4-{n:04d}-fingerprint",
            }
        ],
    }


def create_incident(client) -> int:
    response = client.post("/api/v1/webhooks/alertmanager", json=alert_payload(), headers=AUTH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "accepted" and body["duplicate"] is False
    return int(body["incident_id"])


def make_approved_run(
    client, runbook: str = "rollback-market-query", *, incident_id: Optional[int] = None
) -> tuple:
    """走完计划与四眼审批，停在 approved；返回 (incident_id, run_id)，客户端留在 oncall 会话。"""
    if incident_id is None:
        incident_id = create_incident(client)
    login_as(client, "oncall")
    planned = client.post(f"/api/v1/incidents/{incident_id}/runbooks/{runbook}/plan")
    assert planned.status_code == 201, planned.text
    run_id = int(planned.json()["id"])
    requested = client.post(f"/api/v1/runbook-runs/{run_id}/request-approval", json={"note": "提交四眼审批"})
    assert requested.status_code == 200, requested.text
    for approver in ("approver1", "approver2"):
        login_as(client, approver)
        approved = client.post(f"/api/v1/runbook-runs/{run_id}/approve", json={"note": "已核对回滚步骤与影响范围，同意"})
        assert approved.status_code == 200, approved.text
    login_as(client, "oncall")
    return incident_id, run_id


def make_run(client, runbook: str = "rollback-market-query", *, incident_id: Optional[int] = None, note: str = "按计划发起执行") -> tuple:
    """完整走完四眼审批并请求执行；返回 (incident_id, run_id)，客户端留在 oncall 会话。"""
    incident_id, run_id = make_approved_run(client, runbook, incident_id=incident_id)
    executed = client.post(f"/api/v1/runbook-runs/{run_id}/execute", json={"note": note})
    assert executed.status_code == 200, executed.text
    assert executed.json()["status"] == "execution_requested"
    return incident_id, run_id


def run_rows(run_id: int) -> List[RunbookRunStep]:
    with SessionLocal() as db:
        return list(
            db.execute(
                select(RunbookRunStep).where(RunbookRunStep.run_id == run_id).order_by(RunbookRunStep.seq.asc())
            ).scalars().all()
        )


def get_run(run_id: int) -> RunbookRun:
    with SessionLocal() as db:
        run = db.get(RunbookRun, run_id)
        assert run is not None
        return run


def audit_actions(incident_id: Optional[int] = None) -> List[str]:
    with SessionLocal() as db:
        stmt = select(AuditLog.action).order_by(AuditLog.id.asc())
        if incident_id is not None:
            stmt = stmt.where(AuditLog.incident_id == incident_id)
        return [row for row in db.execute(stmt).scalars().all()]


def audit_payloads(action: str) -> List[dict]:
    with SessionLocal() as db:
        rows = db.execute(select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id.asc())).scalars().all()
        return [dict(row.payload_json or {}) for row in rows]


def event_types(incident_id: int) -> List[str]:
    with SessionLocal() as db:
        rows = db.execute(
            select(IncidentEvent.event_type).where(IncidentEvent.incident_id == incident_id).order_by(IncidentEvent.id.asc())
        ).scalars().all()
        return [row for row in rows]


def assert_chain_valid() -> None:
    with SessionLocal() as db:
        valid, entries, broken_at, reason = verify_audit_chain(db)
        assert valid is True, f"audit chain broken at {broken_at}: {reason}; entries={entries}"


def process_queue(executors: Executors, *, max_runs: int = 10) -> int:
    with SessionLocal() as db:
        return worker_mod.run_once(db, max_runs=max_runs, executors=executors)


# --------------------------------------------------------------------------- 1. success path


def test_rollback_run_succeeds_and_writes_execution_evidence(client):
    seed_demo_users()
    override_today("force_open")
    incident_id, run_id = make_run(client)
    executors = fake_executors(ok_handler)

    assert process_queue(executors) == 1

    run = get_run(run_id)
    assert run.status == "succeeded"
    assert run.verification_passed is True
    assert run.execution_error is None and run.rollback_reason is None
    assert run.executed_by == "executor:dutyflow"
    assert run.execution_attempts == 1
    assert run.execution_started_at is not None and run.execution_finished_at is not None
    assert run.rolled_back_at is None

    steps = run_rows(run_id)
    assert [(s.phase, s.step_id, s.status) for s in steps] == [
        ("step", "s1", "succeeded"),
        ("step", "s2", "succeeded"),
        ("step", "s3", "succeeded"),
        ("verify", "v1", "succeeded"),
        ("verify", "v2", "succeeded"),
        ("rollback", "r1", "skipped"),
    ]
    rollback_step = steps[-1]
    assert rollback_step.error == "未触发回滚（执行与验证均通过）"
    assert rollback_step.started_at is None
    # v2 的延迟验证样本被完整记录：阈值 800ms，实测 120ms。
    quote_step = next(s for s in steps if s.step_id == "v2")
    assert quote_step.result_json["max_duration_ms"] == 800
    assert quote_step.result_json["duration_ms"] == 120
    assert quote_step.result_json["samples"][0]["ok"] is True
    assert steps[0].result_json["revision"] == 3
    assert steps[1].result_json["from_revision"] == 3
    assert steps[1].result_json["new_revision"] == 4

    # 执行器只调用了白名单动作，且回滚预案的 nginx 维护页未被触发。
    assert executors.k8s.calls == [
        ("get_rollout", "dutyflow", "market-query-svc"),
        ("rollout_undo", "dutyflow", "market-query-svc", "previous"),
    ]
    assert executors.nginx.calls == []
    http_urls = [call["url"] for call in executors.http.calls]
    assert http_urls == [
        "http://market-query-svc:9102/healthz",
        "http://market-query-svc:9102/healthz",
        "http://market-query-svc:9102/quote?symbol=600519.SH",
    ]
    assert executors.http.calls[-1]["max_duration_ms"] == 800
    assert executors.http.calls[-1]["attempts"] == 3

    # 审计链：开始 → 成功；事件：开始 → 成功（不回滚）。
    actions = audit_actions(incident_id)
    assert "runbook.execution_started" in actions
    assert "runbook.execution_succeeded" in actions
    assert "runbook.execution_failed" not in actions
    assert "runbook.execution_rolled_back" not in actions
    success_payload = audit_payloads("runbook.execution_succeeded")[-1]
    assert success_payload["attempts"] == 1
    assert success_payload["verification_passed"] is True
    assert success_payload["revisions"]["before"] == 3
    assert success_payload["revisions"]["after"] == 4
    rollback_summary = next(s for s in success_payload["steps"] if s["phase"] == "rollback")
    assert rollback_summary["status"] == "skipped"
    assert success_payload["executor"] == "executor:dutyflow"
    started_payload = audit_payloads("runbook.execution_started")[-1]
    assert started_payload["attempts"] == 1
    events = event_types(incident_id)
    assert events.count("runbook_execution_started") == 1
    assert events.count("runbook_execution_succeeded") == 1
    assert "runbook_rollback_started" not in events

    # 页面：执行回写、验证通过、回滚步骤显示已跳过且不是红色错误；不再自动刷新。
    page = client.get(f"/runbook-runs/{run_id}")
    assert page.status_code == 200
    html = page.text
    assert "执行完成，验证通过" in html
    assert "执行与验证记录" in html
    assert "验证通过" in html
    assert "已跳过" in html
    assert "未触发回滚（执行与验证均通过）" in html
    assert "exec-skip-note" in html
    assert "data-watch-url" not in html
    assert "执行器处理中 · 自动刷新" not in html

    api = client.get(f"/api/v1/runbook-runs/{run_id}")
    assert api.status_code == 200, api.text
    data = api.json()
    assert data["status"] == "succeeded" and data["verification_passed"] is True
    assert data["executed_by"] == "executor:dutyflow"
    assert data["step_counts"] == {"pending": 0, "running": 0, "succeeded": 5, "failed": 0, "skipped": 1}
    assert data["execution_active"] is False and data["is_terminal"] is True
    assert_chain_valid()


# --------------------------------------------------------------------------- 2. verification failure → auto rollback


def test_verification_failure_triggers_automatic_rollback(client):
    seed_demo_users()
    override_today("force_open")
    incident_id, run_id = make_run(client)
    executors = fake_executors(slow_quote_handler)

    assert process_queue(executors) == 1

    run = get_run(run_id)
    assert run.status == "rolled_back"
    assert run.verification_passed is False
    assert run.rolled_back_at is not None
    assert run.executed_by == "executor:dutyflow"
    assert "响应耗时 1500ms 超过阈值 800ms（共尝试 3 次）" in (run.rollback_reason or "")
    assert run.execution_error == run.rollback_reason

    steps = run_rows(run_id)
    by_id = {s.step_id: s for s in steps}
    assert by_id["s1"].status == "succeeded" and by_id["s2"].status == "succeeded" and by_id["s3"].status == "succeeded"
    assert by_id["v1"].status == "succeeded"
    assert by_id["v2"].status == "failed"
    assert "响应耗时 1500ms 超过阈值 800ms" in (by_id["v2"].error or "")
    assert by_id["v2"].result_json["ok"] is False
    assert len(by_id["v2"].result_json["samples"]) == 3
    assert by_id["r1"].status == "succeeded"
    assert by_id["r1"].result_json["mode"] == "maintenance"
    assert by_id["r1"].result_json["expected_status"] == 503
    assert by_id["r1"].error is None

    # 回滚步骤真的打开了 Nginx 维护页（上游 market-query-svc），写入了预期的第 4 条 http 调用之外没有别的动作。
    assert executors.nginx.calls == [("enable", "market-query-svc", "行情服务回滚验证中，请稍后重试")]
    assert executors.k8s.calls == [
        ("get_rollout", "dutyflow", "market-query-svc"),
        ("rollout_undo", "dutyflow", "market-query-svc", "previous"),
    ]

    actions = audit_actions(incident_id)
    assert "runbook.rollback_started" in actions
    assert "runbook.execution_rolled_back" in actions
    assert "runbook.execution_succeeded" not in actions
    rolled = audit_payloads("runbook.execution_rolled_back")[-1]
    assert rolled["failure"]["phase"] == "verify" and rolled["failure"]["step_id"] == "v2"
    assert rolled["rollback"]["ok"] is True
    assert isinstance(rolled["verification"], list) and len(rolled["verification"]) == 2
    rolled_v2 = rolled["verification"][-1]
    assert rolled_v2["step_id"] == "v2" and rolled_v2["status"] == "failed" and rolled_v2["ok"] is False
    events = event_types(incident_id)
    assert events.count("runbook_rollback_started") == 1
    assert events.count("runbook_rollback_succeeded") == 1
    assert events.count("runbook_execution_rolled_back") == 1
    assert "runbook_execution_succeeded" not in events

    page = client.get(f"/runbook-runs/{run_id}")
    assert page.status_code == 200
    html = page.text
    assert "验证失败，已自动回滚止损" in html
    assert "已自动回滚止损" in html
    assert "验证未通过" in html
    assert "失败 / 回滚原因" in html
    assert "响应耗时 1500ms 超过阈值 800ms" in html
    assert "data-watch-url" not in html
    api = client.get(f"/api/v1/runbook-runs/{run_id}").json()
    assert api["status"] == "rolled_back" and api["verification_passed"] is False
    assert api["rollback_reason"] == run.rollback_reason
    assert api["steps"][-1]["status"] == "succeeded"
    assert_chain_valid()


# --------------------------------------------------------------------------- 3. rollback also fails → failed


def test_rollback_failure_marks_run_failed_and_keeps_evidence(client):
    seed_demo_users()
    override_today("force_open")
    incident_id, run_id = make_run(client)
    executors = fake_executors(slow_quote_handler, fail_enable=True)

    assert process_queue(executors) == 1

    run = get_run(run_id)
    assert run.status == "failed"
    assert run.verification_passed is False
    assert run.rolled_back_at is None
    assert run.rollback_reason is None
    error = run.execution_error or ""
    assert "响应耗时 1500ms 超过阈值 800ms" in error
    assert "回滚止损也失败" in error
    assert "nginx_patch_failed" in error
    assert run.executed_by == "executor:dutyflow"

    steps = run_rows(run_id)
    by_id = {s.step_id: s for s in steps}
    assert by_id["v2"].status == "failed"
    assert by_id["r1"].status == "failed"
    assert "nginx_patch_failed" in (by_id["r1"].error or "")

    actions = audit_actions(incident_id)
    assert "runbook.rollback_started" in actions
    assert "runbook.execution_failed" in actions
    assert "runbook.execution_rolled_back" not in actions
    assert "runbook.execution_succeeded" not in actions
    failed = audit_payloads("runbook.execution_failed")[-1]
    assert failed["rollback_failed"] is True
    assert failed["rollback"]["ok"] is False
    assert failed["rollback"]["reason"] == "nginx_patch_failed: patch ConfigMap 失败：connection refused"
    events = event_types(incident_id)
    assert events.count("runbook_rollback_failed") == 1
    assert events.count("runbook_execution_failed") == 1
    assert "runbook_execution_rolled_back" not in events

    page = client.get(f"/runbook-runs/{run_id}")
    assert page.status_code == 200
    html = page.text
    assert "执行失败，需人工介入" in html
    assert "回滚止损也失败" in html
    assert "已自动回滚止损" not in html
    api = client.get(f"/api/v1/runbook-runs/{run_id}").json()
    assert api["status"] == "failed" and api["verification_passed"] is False
    assert api["rollback_reason"] is None
    assert_chain_valid()


# --------------------------------------------------------------------------- 4. no rollback plan → failed


def test_readonly_run_step_failure_skips_rest_without_rollback(client):
    seed_demo_users()
    override_today("force_open")
    incident_id, run_id = make_run(client, "inspect-market-query")
    executors = fake_executors(failing_health_handler)

    assert process_queue(executors) == 1

    run = get_run(run_id)
    assert run.status == "failed"
    assert run.verification_passed is None
    assert run.rollback_reason is None and run.rolled_back_at is None
    assert run.execution_error == "期望 HTTP 200，实际 HTTP 500（共尝试 1 次）"
    assert run.executed_by == "executor:dutyflow"

    steps = run_rows(run_id)
    assert [(s.phase, s.step_id, s.status) for s in steps] == [
        ("step", "s1", "succeeded"),
        ("step", "s2", "failed"),
        ("step", "s3", "skipped"),
        ("verify", "v1", "skipped"),
    ]
    assert steps[1].error == "期望 HTTP 200，实际 HTTP 500（共尝试 1 次）"
    assert steps[2].error == "前置步骤失败，未执行"
    assert executors.k8s.calls == [("get_rollout", "dutyflow", "market-query-svc")]
    assert executors.nginx.calls == []
    assert len(executors.http.calls) == 1  # 只尝试了失败的 /healthz

    actions = audit_actions(incident_id)
    assert "runbook.execution_failed" in actions
    assert "runbook.rollback_started" not in actions
    failed = audit_payloads("runbook.execution_failed")[-1]
    assert failed.get("rollback_failed") is not True
    assert failed["failure"]["phase"] == "step" and failed["failure"]["step_id"] == "s2"
    events = event_types(incident_id)
    assert events.count("runbook_execution_failed") == 1
    assert "runbook_rollback_started" not in events

    page = client.get(f"/runbook-runs/{run_id}")
    assert page.status_code == 200
    html = page.text
    assert "执行失败，需人工介入" in html
    assert "期望 HTTP 200，实际 HTTP 500" in html
    assert "已自动回滚止损" not in html
    assert "data-watch-url" not in html
    assert_chain_valid()


# --------------------------------------------------------------------------- 5. concurrency: only one worker executes


def test_concurrent_workers_claim_and_execute_run_only_once(client):
    seed_demo_users()
    override_today("force_open")
    incident_id, run_id = make_run(client)
    executors = fake_executors(ok_handler)

    barrier = threading.Barrier(2)
    results: List[Optional[str]] = [None, None]
    errors: List[BaseException] = []

    def worker(index: int) -> None:
        try:
            with SessionLocal() as db:
                barrier.wait(timeout=10)
                results[index] = worker_mod.process_once(db, executors=executors)
        except BaseException as exc:  # noqa: BLE001 - 让主线程看到线程内异常
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "worker thread did not finish in time"

    assert errors == []
    assert sorted(r for r in results if r is not None) == ["succeeded"]
    assert results.count(None) == 1
    run = get_run(run_id)
    assert run.status == "succeeded"
    assert run.execution_attempts == 1
    # 只有一个 worker 真正执行：K8s 读取/回滚各一次，审计与事件都只有一份。
    assert [c[0] for c in executors.k8s.calls] == ["get_rollout", "rollout_undo"]
    actions = audit_actions(incident_id)
    assert actions.count("runbook.execution_started") == 1
    assert actions.count("runbook.execution_succeeded") == 1
    events = event_types(incident_id)
    assert events.count("runbook_execution_started") == 1
    assert events.count("runbook_execution_succeeded") == 1
    assert len(run_rows(run_id)) == 6
    assert_chain_valid()


# --------------------------------------------------------------------------- 6. crash recovery


def test_recover_interrupted_runs_respects_lock_and_marks_failed(client):
    seed_demo_users()
    override_today("force_open")
    incident_id, run_id = make_run(client)

    # 模拟执行器领取后崩溃：状态置 executing、步骤 running，但锁仍被死者持有（token 未释放）。
    with SessionLocal() as db:
        claimed = worker_mod._claim_next(db)
        assert claimed is not None and int(claimed.id) == run_id
        from app.executors import engine as engine_mod

        steps = engine_mod._materialize_steps(db, claimed)
        steps[0].status = "running"
        steps[0].started_at = utcnow()
        db.commit()
    with worker_mod._CLAIM_MUTEX:
        token = worker_mod._CLAIM_TOKENS.pop(run_id)
    assert token

    # 锁仍被占用时，恢复流程不得动这个 run。
    with SessionLocal() as db:
        assert worker_mod.recover_interrupted_runs(db) == 0
    assert get_run(run_id).status == "executing"

    release_run_lock(run_id, token)
    with SessionLocal() as db:
        assert worker_mod.recover_interrupted_runs(db) == 1
    run = get_run(run_id)
    assert run.status == "failed"
    assert "执行器重启" in (run.execution_error or "")
    assert run.execution_finished_at is not None
    steps = run_rows(run_id)
    assert steps[0].status == "failed" and steps[0].error == "执行器中断"
    assert steps[1].status == "skipped" and steps[1].error == "执行器中断"
    assert [s.status for s in steps[2:]] == ["skipped"] * 4
    assert all(s.error == "执行器中断" for s in steps[2:])
    actions = audit_actions(incident_id)
    # 模拟的是「领取后、开始审计前」崩溃：恢复流程只写 execution_failed，不补写 execution_started。
    assert actions.count("runbook.execution_started") == 0
    assert actions.count("runbook.execution_failed") == 1
    payload = audit_payloads("runbook.execution_failed")[-1]
    assert payload["interrupted"] is True
    events = event_types(incident_id)
    assert events.count("runbook_execution_failed") == 1
    assert "runbook_execution_succeeded" not in events
    # 已 failed 的计划不会被重复回收或再次领取。
    with SessionLocal() as db:
        assert worker_mod.recover_interrupted_runs(db) == 0
    assert process_queue(fake_executors(ok_handler)) == 0

    page = client.get(f"/runbook-runs/{run_id}")
    assert page.status_code == 200
    assert "执行失败，需人工介入" in page.text
    assert "执行器重启" in page.text
    assert "data-watch-url" not in page.text
    assert_chain_valid()


# --------------------------------------------------------------------------- 7. stale execution_requested expires


def test_expired_execution_request_is_not_executed(client):
    seed_demo_users()
    override_today("force_open")
    incident_id, run_id = make_run(client)
    with SessionLocal() as db:
        run = db.get(RunbookRun, run_id)
        assert run is not None
        run.execution_expires_at = utcnow() - timedelta(seconds=5)
        db.commit()

    executors = fake_executors(ok_handler)
    assert process_queue(executors) == 0
    assert executors.k8s.calls == [] and executors.nginx.calls == [] and executors.http.calls == []

    run = get_run(run_id)
    assert run.status == "expired"
    assert run.expired_at is not None
    assert run.execution_started_at is None and run.executed_by is None
    assert run_rows(run_id) == []
    actions = audit_actions(incident_id)
    assert "runbook.expired" in actions
    assert "runbook.execution_started" not in actions
    expired_payload = audit_payloads("runbook.expired")[-1]
    assert expired_payload["phase"] == "execution" and expired_payload["run_no"] == run.run_no
    page = client.get(f"/runbook-runs/{run_id}")
    assert page.status_code == 200
    assert "计划已过期" in page.text
    assert "data-watch-url" not in page.text
    assert_chain_valid()


# --------------------------------------------------------------------------- 8. queue consumption & idempotency


def test_run_once_consumes_queue_in_order_and_is_idempotent(client):
    seed_demo_users()
    override_today("force_open")
    incident_a, run_a = make_run(client)
    incident_b, run_b = make_run(client)
    assert run_a < run_b
    executors = fake_executors(ok_handler)

    assert process_queue(executors, max_runs=10) == 2
    assert get_run(run_a).status == "succeeded"
    assert get_run(run_b).status == "succeeded"
    assert [c[0] for c in executors.k8s.calls].count("get_rollout") == 2
    assert [c[0] for c in executors.k8s.calls].count("rollout_undo") == 2
    # 再跑一次：队列已空，不重复执行，也不新增任何审计/事件。
    before_actions = len(audit_actions())
    before_events = len(event_types(incident_a)) + len(event_types(incident_b))
    assert process_queue(executors, max_runs=10) == 0
    assert len(audit_actions()) == before_actions
    assert len(event_types(incident_a)) + len(event_types(incident_b)) == before_events
    assert get_run(run_a).execution_attempts == 1 and get_run(run_b).execution_attempts == 1
    assert_chain_valid()


# --------------------------------------------------------------------------- 9. pages, auto-refresh & approvals queue


def test_run_page_auto_refreshes_while_executing_and_approvals_queue_shows_queued(client):
    seed_demo_users()
    override_today("force_open")
    incident_id, run_id = make_run(client, note="按计划执行回滚，等待执行器")
    run = get_run(run_id)
    assert run.status == "execution_requested"

    page = client.get(f"/runbook-runs/{run_id}")
    assert page.status_code == 200
    html = page.text
    assert 'data-watch-url="/api/v1/runbook-runs/%d"' % run_id in html
    assert 'data-watch-interval="3000"' in html
    assert "执行请求已记录，等待执行器" in html
    assert "执行器处理中 · 自动刷新" in html
    assert "执行器处理中 · 本页每 3 秒自动刷新" in html
    assert "data-watch-url" in html
    assert "已跳过" not in html

    # 审批队列：执行中的计划计入 QUEUED，并在历史表格中显示发起人与备注。
    login_as(client, "approver1")
    queue = client.get("/approvals")
    assert queue.status_code == 200
    qhtml = queue.text
    assert "执行队列" in qhtml and "已终结" in qhtml
    assert run.run_no in qhtml
    assert "按计划执行回滚，等待执行器" in qhtml
    assert "等待审批" in qhtml

    # 观察者/审批人打开执行中的计划页：仍可看到自动刷新与等待文案。
    watched = client.get(f"/runbook-runs/{run_id}")
    assert watched.status_code == 200
    assert f'data-watch-url="/api/v1/runbook-runs/{run_id}"' in watched.text
    assert "执行请求已记录，等待执行器" in watched.text

    # 执行器消费后：页面不再自动刷新，审批队列把该计划归入 CLOSED 历史。
    assert process_queue(fake_executors(ok_handler)) == 1
    login_as(client, "oncall")
    done = client.get(f"/runbook-runs/{run_id}")
    assert done.status_code == 200
    assert "data-watch-url" not in done.text
    assert "执行完成，验证通过" in done.text
    login_as(client, "approver1")
    qdone = client.get("/approvals")
    assert qdone.status_code == 200
    assert run.run_no in qdone.text
    assert "执行完成并通过验证" in qdone.text
    assert_chain_valid()


# --------------------------------------------------------------------------- 10. audit chain state tamper


def test_verify_detects_missing_chain_state_and_append_refuses_to_rebuild():
    with SessionLocal() as db:
        append_audit(db, action="test.a", actor="user:t", payload={"n": 1})
        db.commit()
        append_audit(db, action="test.b", actor="user:t", payload={"n": 2})
        db.commit()
        assert verify_audit_chain(db)[0] is True

        # 攻击者删掉链头状态行，试图让后续删尾不留痕迹。
        db.execute(delete(AuditChainState))
        db.commit()
        valid, entries, broken_at, reason = verify_audit_chain(db)
        assert valid is False and entries == 2 and broken_at is not None
        assert "审计链状态行缺失" in (reason or "")

        # 下一次追加不得静默按现存记录重建链头。
        with pytest.raises(AuditChainIntegrityError):
            append_audit(db, action="test.c", actor="user:t", payload={"n": 3})
        db.rollback()
        assert len(db.execute(select(AuditLog)).scalars().all()) == 2

    # 没有历史记录的空库首次追加仍可正常初始化状态行。
    with SessionLocal() as db:
        db.execute(delete(AuditLog))
        db.commit()
        append_audit(db, action="test.fresh", actor="user:t", payload={})
        db.commit()
        valid, entries, broken_at, reason = verify_audit_chain(db)
        assert valid is True and entries == 1 and broken_at is None and reason is None


# --------------------------------------------------------------------------- 11. concurrency: row lock serializes writers


def test_concurrent_execute_requests_only_one_wins(client):
    """两个并发 execute 请求：行锁/写事务串行化后只有一个成功，另一个 409 approval_required。"""
    seed_demo_users()
    override_today("force_open")
    _, run_id = make_approved_run(client)

    barrier = threading.Barrier(2)
    results: List[tuple] = []
    guard = threading.Lock()

    def worker() -> None:
        barrier.wait()
        with SessionLocal() as db:
            try:
                run = execute_run(db, run_id=run_id, actor="user:oncall", note="并发执行请求")
                outcome = ("ok", run.status)
            except RunbookError as exc:
                db.rollback()
                outcome = ("error", exc.code)
        with guard:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "并发执行请求线程超时"

    assert sorted(results) == [("error", "approval_required"), ("ok", "execution_requested")]
    run = get_run(run_id)
    assert run.status == "execution_requested"
    assert run.execution_attempts == 0
    assert audit_actions().count("runbook.execution_requested") == 1
    assert_chain_valid()


def test_concurrent_approvals_both_count_toward_quorum(client):
    """两名审批人并发投票：第二票不会因各自只看到 1 票而卡在 pending_approval。"""
    seed_demo_users()
    override_today("force_open")
    incident_id = create_incident(client)
    login_as(client, "oncall")
    planned = client.post(f"/api/v1/incidents/{incident_id}/runbooks/rollback-market-query/plan")
    assert planned.status_code == 201, planned.text
    run_id = int(planned.json()["id"])
    requested = client.post(f"/api/v1/runbook-runs/{run_id}/request-approval", json={"note": "提交四眼审批"})
    assert requested.status_code == 200, requested.text

    barrier = threading.Barrier(2)
    results: List[tuple] = []
    guard = threading.Lock()

    def worker(approver: str) -> None:
        barrier.wait()
        with SessionLocal() as db:
            try:
                run = approve_run(db, run_id=run_id, actor=f"user:{approver}", note="并发审批")
                outcome = ("ok", run.status)
            except RunbookError as exc:
                db.rollback()
                outcome = ("error", exc.code)
        with guard:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("approver1", "approver2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "并发审批线程超时"

    assert sorted(outcome for outcome, _ in results) == ["ok", "ok"], results
    assert sorted(status for _, status in results) == ["approved", "pending_approval"]
    run = get_run(run_id)
    assert run.status == "approved"
    assert run.approved_at is not None and run.execution_expires_at is not None
    with SessionLocal() as db:
        rows = (
            db.execute(select(RunbookApproval).where(RunbookApproval.run_id == run_id))
            .scalars()
            .all()
        )
        assert sorted(row.approver for row in rows) == ["user:approver1", "user:approver2"]
    assert audit_actions().count("approval.approved") == 2
    assert_chain_valid()


# --------------------------------------------------------------------------- 12. worker idle read-transaction reset
# 回归背景：2026-12-28 云端 smoke_m4 卡在「待执行」。worker 的 Session 在进程生命周期内复用，
# MySQL REPEATABLE READ 下空闲轮询不结束事务 → 读视图冻结在启动时刻 → 新提交的
# execution_requested 计划永远不可见。以下用例锁住「空手而归必须结束读事务」这一契约。


class _RowsResult:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _IdleClaimSession:
    """最小 Session 替身：只关心 _claim_next 空手而归时会不会 rollback 结束读事务。"""

    def __init__(self, candidates=()):
        self._candidates = list(candidates)
        self.rollbacks = 0
        self.commits = 0

    def execute(self, _stmt):
        return _RowsResult(self._candidates)

    def rollback(self):
        self.rollbacks += 1

    def commit(self):
        self.commits += 1


def test_claim_next_with_empty_queue_ends_read_transaction(monkeypatch):
    monkeypatch.setattr(worker_mod, "_expire_requested_runs", lambda _db, now=None: 0)
    db = _IdleClaimSession()
    assert worker_mod._claim_next(db) is None
    assert db.rollbacks == 1
    assert db.commits == 0


def test_claim_next_ends_read_transaction_when_lock_backend_unavailable(monkeypatch):
    from app.executors.locks import LockBackendError

    monkeypatch.setattr(worker_mod, "_expire_requested_runs", lambda _db, now=None: 0)

    def _raise(_run_id):
        raise LockBackendError("redis down")

    monkeypatch.setattr(worker_mod, "acquire_run_lock", _raise)
    db = _IdleClaimSession([1])
    assert worker_mod._claim_next(db) is None
    assert db.rollbacks == 1
    assert db.commits == 0


def test_claim_next_ends_read_transaction_when_all_candidates_locked(monkeypatch):
    monkeypatch.setattr(worker_mod, "_expire_requested_runs", lambda _db, now=None: 0)
    monkeypatch.setattr(worker_mod, "acquire_run_lock", lambda _run_id: (False, None))
    db = _IdleClaimSession([1, 2])
    assert worker_mod._claim_next(db) is None
    assert db.rollbacks == 1
    assert db.commits == 0


def test_run_once_ends_read_transaction_when_queue_empty(monkeypatch):
    class _Session:
        def __init__(self):
            self.rollbacks = 0

        def rollback(self):
            self.rollbacks += 1

    monkeypatch.setattr(worker_mod, "process_once", lambda *_args, **_kwargs: None)
    db = _Session()
    assert worker_mod.run_once(db, max_runs=3) == 0
    assert db.rollbacks == 1


def test_run_forever_rolls_back_read_transaction_on_each_idle_poll(monkeypatch):
    """启动回收后 rollback 一次；之后每轮空轮询都 rollback，保证下一轮拿到新的读视图。"""

    class _StopAfterThreePolls:
        def __init__(self):
            self.waits = 0

        def is_set(self):
            return self.waits >= 3

        def wait(self, _timeout):
            self.waits += 1

    class _Session:
        def __init__(self):
            self.rollbacks = 0
            self.closed = False

        def rollback(self):
            self.rollbacks += 1

        def close(self):
            self.closed = True

    db = _Session()
    monkeypatch.setattr(worker_mod, "SessionLocal", lambda: db)
    monkeypatch.setattr(worker_mod, "recover_interrupted_runs", lambda _db, **_kwargs: 0)
    monkeypatch.setattr(worker_mod, "process_once", lambda *_args, **_kwargs: None)
    worker_mod.run_forever(stop_event=_StopAfterThreePolls(), poll_seconds=0.0)
    assert db.closed is True
    assert db.rollbacks == 4  # 启动回收后 1 次 + 3 轮空轮询各 1 次


def test_mysql_isolation_level_is_read_committed():
    from app import db as db_mod

    assert db_mod._isolation_level_for("mysql+pymysql://u:p@10.0.2.1:3306/dutyflow?charset=utf8mb4") == "READ COMMITTED"
    assert db_mod._isolation_level_for("sqlite:///./dev.db") is None
