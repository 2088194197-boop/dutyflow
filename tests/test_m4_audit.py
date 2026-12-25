"""M4 审计链：并发追加不分叉、尾部删除与状态行不一致可检出、正常链可校验。

被测实现：app/audit.py（AuditChainState 单行 + SELECT FOR UPDATE / SQLite BEGIN IMMEDIATE）。
"""
import threading

from sqlalchemy import delete, select

from app.audit import GENESIS_HASH, append_audit, verify_audit_chain
from app.db import SessionLocal
from app.models import AuditChainState, AuditLog

CONCURRENT_WRITERS = 20


def _append(db, *, action="test.action", actor="user:tester", payload=None, incident_id=None):
    entry = append_audit(
        db,
        action=action,
        actor=actor,
        payload=payload if payload is not None else {"note": "ok"},
        incident_id=incident_id,
    )
    db.commit()
    return entry.id


def _all_entries(db):
    return db.execute(select(AuditLog).order_by(AuditLog.id.asc())).scalars().all()


def test_concurrent_append_audit_keeps_single_unforked_chain():
    barrier = threading.Barrier(CONCURRENT_WRITERS)
    errors = []
    results = []

    def worker(index: int) -> None:
        db = SessionLocal()
        try:
            barrier.wait(timeout=20)
            entry = append_audit(
                db,
                action="test.concurrent",
                actor=f"user:t{index}",
                payload={"index": index, "note": "并发写入"},
            )
            db.commit()
            results.append((index, entry.id))
        except Exception as exc:  # noqa: BLE001 - 汇总到主线程统一断言
            errors.append((index, repr(exc)))
            db.rollback()
        finally:
            db.close()

    threads = [
        threading.Thread(target=worker, args=(index,), name=f"audit-writer-{index}")
        for index in range(CONCURRENT_WRITERS)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not any(thread.is_alive() for thread in threads), "并发写入线程未在超时内结束"
    assert errors == []
    assert len(results) == CONCURRENT_WRITERS

    with SessionLocal() as db:
        valid, count, broken_at, reason = verify_audit_chain(db)
        entries = _all_entries(db)
        state = db.get(AuditChainState, 1)

    assert valid is True
    assert count == CONCURRENT_WRITERS
    assert broken_at is None
    assert reason is None
    assert len(entries) == CONCURRENT_WRITERS
    assert len({entry.id for entry in entries}) == CONCURRENT_WRITERS

    # 按 id 排序后 prev_hash 必须严格等于上一条的 entry_hash：一条链，无分叉。
    assert entries[0].prev_hash == GENESIS_HASH
    for previous, current in zip(entries, entries[1:]):
        assert current.prev_hash == previous.entry_hash, (
            f"记录 #{current.id} 的 prev_hash 与上一条 #{previous.id} 不连续"
        )
    assert len({entry.prev_hash for entry in entries}) == CONCURRENT_WRITERS
    assert len({entry.entry_hash for entry in entries}) == CONCURRENT_WRITERS

    # 20 条并发写入全部落库，且每条 actor/payload 都能对应上。
    assert sorted(entry.actor for entry in entries) == sorted(
        f"user:t{index}" for index in range(CONCURRENT_WRITERS)
    )
    assert {(entry.payload_json["index"], entry.actor) for entry in entries} == {
        (index, f"user:t{index}") for index in range(CONCURRENT_WRITERS)
    }

    # 状态行恰好指向真实链尾。
    assert state is not None
    assert state.entries == CONCURRENT_WRITERS
    assert state.last_id == entries[-1].id
    assert state.last_hash == entries[-1].entry_hash


def test_verify_detects_deleted_tail_entry():
    with SessionLocal() as db:
        ids = [
            _append(db, action="test.chain", actor=f"user:t{index}", payload={"seq": index})
            for index in range(3)
        ]
    assert len(ids) == 3

    # 绕过 append_audit 直接删掉最后一条审计记录（状态行仍停留在 3 条）。
    with SessionLocal() as db:
        db.execute(delete(AuditLog).where(AuditLog.id == ids[-1]))
        db.commit()

    with SessionLocal() as db:
        valid, count, broken_at, reason = verify_audit_chain(db)
        state = db.get(AuditChainState, 1)

    assert valid is False
    assert count == 2
    # 状态行 last_id 指向已删除的 3，broken_at 回退到现存最后一条记录 id。
    assert broken_at == ids[-2]
    assert reason is not None
    assert "状态" in reason and "不一致" in reason
    assert "删除" in reason
    assert state is not None
    assert f"状态行记录 {state.entries} 条" in reason
    assert "实际 2 条" in reason


def test_verify_detects_state_entries_mismatch():
    with SessionLocal() as db:
        _append(db, action="test.chain", actor="user:t0", payload={"seq": 0})
        _append(db, action="test.chain", actor="user:t1", payload={"seq": 1})
    with SessionLocal() as db:
        state = db.get(AuditChainState, 1)
        assert state is not None
        state.entries = 7
        db.commit()
        state_last_id = state.last_id

    with SessionLocal() as db:
        entries = _all_entries(db)
        valid, count, broken_at, reason = verify_audit_chain(db)

    assert valid is False
    assert count == 2
    assert broken_at == state_last_id == entries[-1].id
    assert reason is not None
    assert "状态" in reason and "不一致" in reason
    assert "状态行记录 7 条" in reason
    assert "实际 2 条" in reason


def test_verify_detects_state_last_hash_mismatch():
    with SessionLocal() as db:
        _append(db, action="test.chain", actor="user:t0", payload={"seq": 0})
        _append(db, action="test.chain", actor="user:t1", payload={"seq": 1})
    with SessionLocal() as db:
        entries = _all_entries(db)
        real_last_hash = entries[-1].entry_hash
        last_id = entries[-1].id
        state = db.get(AuditChainState, 1)
        assert state is not None
        state.last_hash = "f" * 64
        db.commit()

    assert state.last_hash != real_last_hash
    with SessionLocal() as db:
        valid, count, broken_at, reason = verify_audit_chain(db)

    # 记录本身仍连续可复算，只有状态行 last_hash 与真实链尾不一致。
    assert valid is False
    assert count == 2
    assert broken_at == last_id
    assert reason is not None
    assert "状态" in reason and "不一致" in reason


def test_verify_accepts_normal_chain_including_login_without_incident():
    with SessionLocal() as db:
        login_id = _append(
            db,
            action="auth.login",
            actor="user:opsadmin",
            payload={"username": "opsadmin", "ip": "127.0.0.1"},
            incident_id=None,
        )
        logout_id = _append(
            db,
            action="auth.logout",
            actor="user:opsadmin",
            payload={"username": "opsadmin"},
            incident_id=None,
        )
        note_id = _append(
            db,
            action="test.note",
            actor="user:t1",
            payload={"note": "正常记录"},
            incident_id=None,
        )

    with SessionLocal() as db:
        entries = _all_entries(db)
        state = db.get(AuditChainState, 1)
        valid, count, broken_at, reason = verify_audit_chain(db)

    assert valid is True
    assert count == 3
    assert broken_at is None
    assert reason is None
    assert [entry.id for entry in entries] == [login_id, logout_id, note_id]
    assert [entry.action for entry in entries] == ["auth.login", "auth.logout", "test.note"]
    assert all(entry.incident_id is None for entry in entries)
    assert entries[0].prev_hash == GENESIS_HASH
    for previous, current in zip(entries, entries[1:]):
        assert current.prev_hash == previous.entry_hash
    assert state is not None
    assert state.entries == 3
    assert state.last_id == note_id
    assert state.last_hash == entries[-1].entry_hash


def test_verify_detects_tampered_payload():
    with SessionLocal() as db:
        _append(db, action="test.chain", actor="user:t0", payload={"amount": 1})
        second_id = _append(db, action="test.chain", actor="user:t1", payload={"amount": 2})
    with SessionLocal() as db:
        entry = db.get(AuditLog, second_id)
        assert entry is not None
        entry.payload_json = {"amount": 999}
        db.commit()
    with SessionLocal() as db:
        valid, count, broken_at, reason = verify_audit_chain(db)

    assert valid is False
    assert count == 2
    assert broken_at == second_id
    assert reason is not None
    assert ("entry_hash" in reason) or ("篡改" in reason)
