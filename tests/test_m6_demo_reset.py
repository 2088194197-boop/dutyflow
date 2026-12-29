"""M6：演示数据一键重置脚本（scripts/reset_demo.py）的单元测试。

覆盖：无 --yes 拒绝、--dry-run 只读、--yes 清空业务表但保留账号、审计链归零并仍 valid、
覆盖/通知/导出/复盘/步骤等表全部清空、幂等、缺失审计状态行重建、Redis 不可达不抛异常、
数据库连接串脱敏、演示服务不可达只返回错误。
"""
from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import select

from app.audit import GENESIS_HASH, verify_audit_chain
from app.db import SessionLocal
from app.models import AuditChainState, Notification, User
from app.timeutil import utcnow
from scripts import reset_demo
from test_m4_engine import (
    AUTH,
    alert_payload,
    assert_chain_valid,
    create_incident,
    fake_executors,
    login_as,
    make_run,
    override_today,
    process_queue,
    seed_demo_users,
)


def _seed_business_data(client):
    """造出覆盖全部业务表的真实数据：事故/告警/事件/计划/审批/步骤/复盘/导出/审计/覆盖/通知。"""
    seed_demo_users()
    # 交易时段默认冻结高风险预案；先人工覆盖为可执行，最后也验证覆盖随重置被清空。
    override_today("force_open", note="演示重置测试覆盖")
    incident_id = create_incident(client)
    _, run_id = make_run(client, incident_id=incident_id)
    assert process_queue(fake_executors()) >= 1

    login_as(client, "oncall")
    saved = client.put(
        f"/api/v1/incidents/{incident_id}/postmortem",
        json={"impact_note": "演示重置测试：影响补充", "owner": "oncall"},
    )
    assert saved.status_code == 200, saved.text
    exported = client.get(f"/api/v1/incidents/{incident_id}/evidence?format=json")
    assert exported.status_code == 200, exported.text

    with SessionLocal() as db:
        db.add(
            Notification(
                event_key="demo-reset-test-evt",
                event_type="incident.created",
                incident_id=incident_id,
                channel="simulated-oncall",
                message="演示重置测试通知",
                created_at=utcnow(),
            )
        )
        db.commit()
    return incident_id, run_id


def _business_counts() -> dict:
    with SessionLocal() as db:
        return reset_demo.table_counts(db)


def test_requires_yes_and_leaves_data_untouched(client, capsys):
    _seed_business_data(client)
    before = _business_counts()
    assert before["incidents"] == 1
    assert before["notifications"] == 1
    assert before["incident_postmortems"] == 1
    assert before["evidence_exports"] == 1
    assert before["freeze_overrides"] == 1
    assert before["audit_logs"] > 0

    code = reset_demo.main(["--skip-service"])
    out = capsys.readouterr()

    assert code == 2
    assert "需要 --yes" in out.err
    assert "dry-run" in out.err
    assert _business_counts() == before


def test_dry_run_reports_counts_without_modifying(client, capsys):
    _seed_business_data(client)
    before = _business_counts()

    code = reset_demo.main(["--dry-run", "--skip-service"])
    out = capsys.readouterr()

    assert code == 0
    assert "dry-run：未修改任何数据" in out.out
    assert "notifications" in out.out and "audit_logs" in out.out
    assert "保留 users / schema_migrations" in out.out
    assert _business_counts() == before


def test_yes_wipes_business_data_keeps_users_and_resets_chain(client, capsys):
    incident_id, run_id = _seed_business_data(client)
    before = _business_counts()

    # memory 后端下自动跳过 Redis / RabbitMQ；只额外跳过演示服务。
    code = reset_demo.main(["--yes", "--skip-service"])
    out = capsys.readouterr().out

    assert code == 0, out
    assert "跳过 Redis" in out
    assert "跳过 RabbitMQ" in out
    assert "审计链：valid=True, entries=0" in out
    assert "保留账号：3 个" in out

    after = _business_counts()
    for table in reset_demo.WIPE_TABLE_NAMES:
        assert after[table] == 0, table
    assert before["incidents"] == 1 and before["runbook_run_steps"] >= 1

    with SessionLocal() as db:
        users = db.execute(select(User).order_by(User.id.asc())).scalars().all()
        assert [u.username for u in users] == ["oncall", "approver1", "approver2"]
        assert [u.role for u in users] == ["requester", "approver", "approver"]
        state = db.get(AuditChainState, 1)
        assert state is not None
        assert state.entries == 0
        assert state.last_id == 0
        assert state.last_hash == GENESIS_HASH
        valid, entries, broken_at, reason = verify_audit_chain(db)
        assert (valid, entries, broken_at) == (True, 0, None), reason

    # 重置后新事故从 #1 开始，审计链从空链重新累计且保持 valid。
    response = client.post("/api/v1/webhooks/alertmanager", json=alert_payload(), headers=AUTH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["duplicate"] is False
    assert body["incident_id"] == 1
    with SessionLocal() as db:
        valid, entries, broken_at, _ = verify_audit_chain(db)
        assert valid is True and broken_at is None
        assert entries >= 1
    assert_chain_valid()


def test_reset_is_idempotent(client, capsys):
    _seed_business_data(client)
    assert reset_demo.main(["--yes", "--skip-service"]) == 0
    capsys.readouterr()

    assert reset_demo.main(["--yes", "--skip-service"]) == 0
    out = capsys.readouterr().out
    assert "DB 已清空 0 行" in out
    assert "审计链：valid=True, entries=0" in out
    assert "保留账号：3 个" in out

    after = _business_counts()
    assert all(after[table] == 0 for table in reset_demo.WIPE_TABLE_NAMES)
    with SessionLocal() as db:
        assert len(db.execute(select(User)).scalars().all()) == 3


def test_reset_database_recreates_missing_audit_state_row(client):
    _seed_business_data(client)
    with SessionLocal() as db:
        state = db.get(AuditChainState, 1)
        assert state is not None
        db.delete(state)
        db.commit()

    with SessionLocal() as db:
        outcome = reset_demo.reset_database(db)
        assert outcome["deleted"]["audit_logs"] > 0

    with SessionLocal() as db:
        state = db.get(AuditChainState, 1)
        assert state is not None
        assert (state.entries, state.last_id, state.last_hash) == (0, 0, GENESIS_HASH)
        valid, entries, broken_at, reason = verify_audit_chain(db)
        assert (valid, entries, broken_at) == (True, 0, None), reason


def test_clear_redis_unreachable_returns_error_without_raising():
    result = reset_demo.clear_redis("redis://127.0.0.1:1/0", timeout=0.5)
    assert result["cleared"] == 0
    assert result["error"]


def test_reset_demo_service_unreachable_returns_error_without_raising():
    result = reset_demo.reset_demo_service("http://127.0.0.1:1", timeout=0.5)
    assert result["ok"] is False
    assert result["error"]


def test_mask_database_url_hides_password():
    masked = reset_demo.mask_database_url(
        "mysql+pymysql://dutyflow:super-secret@10.0.2.1:3306/dutyflow?charset=utf8mb4"
    )
    assert "super-secret" not in masked
    assert "dutyflow:***@10.0.2.1:3306/dutyflow" in masked
    assert reset_demo.mask_database_url("sqlite:///dev.db") == "sqlite:///dev.db"


def test_redis_needed_only_when_any_backend_is_redis():
    assert reset_demo._redis_needed(
        SimpleNamespace(dedupe_backend="memory", session_backend="memory", lock_backend="memory")
    ) is False
    assert reset_demo._redis_needed(
        SimpleNamespace(dedupe_backend="redis", session_backend="memory", lock_backend="memory")
    ) is True
    assert reset_demo._redis_needed(
        SimpleNamespace(dedupe_backend="memory", session_backend="redis", lock_backend="memory")
    ) is True
    assert reset_demo._redis_needed(
        SimpleNamespace(dedupe_backend="memory", session_backend="memory", lock_backend="redis")
    ) is True
