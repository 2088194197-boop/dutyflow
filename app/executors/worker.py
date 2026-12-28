"""M4 执行器 worker：轮询 execution_requested 的计划，抢锁 + DB 条件更新后交给 engine 执行。

运行方式：
  - K8s：`python -m app.executors.worker --loop`（Deployment executor，单副本 Recreate）
  - 本地/测试：`python -m app.executors.worker --once` 或 `process_once(db)`

并发安全两道闸：
  1) Redis 锁（SET NX EX）：同一时刻只有一个 worker 处理同一个 run；Redis 不可用 → fail closed 不领取。
  2) DB 条件更新：`UPDATE runbook_runs SET status='executing' WHERE id=? AND status='execution_requested'`，
     只有 rowcount==1 的 worker 才继续；即使锁失效也不会重复执行。
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from typing import Any, Dict, Optional

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import SessionLocal
from ..models import RunbookRun
from ..services.runbook_workflow import (
    STATUS_EXECUTING,
    STATUS_EXECUTION_REQUESTED,
    STATUS_VERIFYING,
)
from ..timeutil import utcnow
from .base import Executors, get_executors
from .engine import execute_claimed_run, mark_interrupted_run
from .locks import LockBackendError, acquire_run_lock, release_run_lock

logger = logging.getLogger(__name__)

# claim 成功到执行结束之间持有 token，用于 finally 释放锁
_CLAIM_TOKENS: Dict[int, str] = {}
_CLAIM_MUTEX = threading.Lock()


def _expire_requested_runs(db: Session, now=None) -> int:
    """把超过执行窗口仍未消费的 execution_requested 计划标成 expired（与 M3 审批过期语义一致）。"""
    now = now or utcnow()
    from ..services.runbook_workflow import expire_stale_runs

    expired = expire_stale_runs(db, now=now)
    if expired:
        logger.info("expired %s stale execution request(s)", expired)
    return expired


def _claim_next(db: Session, *, now=None) -> Optional[RunbookRun]:
    """领取一个待执行计划；没有领取到时必须 rollback() 结束只读事务。

    M4 云端事故复盘（2026-12-28）：worker 的 Session 在进程生命周期内复用。MySQL 默认
    REPEATABLE READ 下，如果空闲轮询一直不结束事务，后续 SELECT 会复用启动时的读视图，
    启动之后才创建的 execution_requested 计划对 worker 永远不可见（页面一直显示「待执行」，
    日志只有启动行）。所以「空队列 / 锁不可用 / 锁被占用」这些空手而归的分支都要结束读事务，
    下一轮才能看到新提交的计划。
    """
    now = now or utcnow()
    _expire_requested_runs(db, now=now)
    candidates = (
        db.execute(
            select(RunbookRun.id)
            .where(
                RunbookRun.status == STATUS_EXECUTION_REQUESTED,
                or_(RunbookRun.execution_expires_at.is_(None), RunbookRun.execution_expires_at > now),
            )
            .order_by(RunbookRun.id.asc())
            .limit(5)
        )
        .scalars()
        .all()
    )
    if not candidates:
        db.rollback()
        return None
    for run_id in candidates:
        try:
            acquired, token = acquire_run_lock(run_id)
        except LockBackendError as exc:
            logger.error("skip claiming run %s: %s", run_id, exc)
            db.rollback()
            return None
        if not acquired:
            continue
        try:
            result = db.execute(
                update(RunbookRun)
                .where(RunbookRun.id == run_id, RunbookRun.status == STATUS_EXECUTION_REQUESTED)
                .values(
                    status=STATUS_EXECUTING,
                    execution_started_at=now,
                    execution_attempts=RunbookRun.execution_attempts + 1,
                    updated_at=now,
                )
            )
            db.commit()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            release_run_lock(run_id, token)
            logger.error("claim run %s failed: %s", run_id, exc)
            return None
        if result.rowcount != 1:
            release_run_lock(run_id, token)
            continue
        run = db.get(RunbookRun, run_id)
        if run is None:
            release_run_lock(run_id, token)
            continue
        with _CLAIM_MUTEX:
            _CLAIM_TOKENS[int(run_id)] = token
        logger.info("claimed run %s (%s) attempt=%s", run.run_no, run.runbook_name, run.execution_attempts)
        return run
    db.rollback()
    return None


def process_once(db: Session, *, executors: Optional[Executors] = None, now=None) -> Optional[str]:
    """领取并执行一个待执行计划；没有任务返回 None，否则返回最终状态。"""
    run = _claim_next(db, now=now)
    if run is None:
        return None
    run_id = int(run.id)
    with _CLAIM_MUTEX:
        token = _CLAIM_TOKENS.pop(run_id, None)
    try:
        return execute_claimed_run(db, run, executors=executors, now=now)
    except Exception as exc:  # noqa: BLE001 - worker 不能因单个计划崩溃，尽量把计划落 failed
        logger.exception("unexpected executor error on run %s", run.run_no)
        try:
            db.rollback()
            fresh = db.get(RunbookRun, run_id)
            if fresh is not None and fresh.status in (STATUS_EXECUTING, STATUS_VERIFYING):
                mark_interrupted_run(
                    db,
                    fresh,
                    reason=f"执行器内部错误：{type(exc).__name__}: {exc}",
                    now=now,
                )
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("failed to mark run %s as failed", run_id)
        return None
    finally:
        if token:
            release_run_lock(run_id, token)


def recover_interrupted_runs(db: Session, *, now=None) -> int:
    """回收孤儿计划：状态在 executing/verifying 但没有任何 worker 持有锁（典型是执行器 Pod 重启）。"""
    now = now or utcnow()
    runs = (
        db.execute(
            select(RunbookRun)
            .where(RunbookRun.status.in_((STATUS_EXECUTING, STATUS_VERIFYING)))
            .order_by(RunbookRun.id.asc())
        )
        .scalars()
        .all()
    )
    recovered = 0
    for run in runs:
        try:
            acquired, token = acquire_run_lock(int(run.id))
        except LockBackendError as exc:
            logger.error("cannot check interrupted run %s: %s", run.run_no, exc)
            continue
        if not acquired:
            continue
        try:
            mark_interrupted_run(
                db,
                run,
                reason="执行器重启，执行中的计划被中断并标记失败；请确认现场后重新生成计划并走四眼审批",
                now=now,
            )
            recovered += 1
        finally:
            release_run_lock(int(run.id), token)
    return recovered


def run_once(db: Session, *, max_runs: int = 50, executors: Optional[Executors] = None, now=None) -> int:
    """一次性消费队列（本地演示/测试）；返回本次处理的计划数。"""
    handled = 0
    while handled < max_runs:
        status = process_once(db, executors=executors, now=now)
        if status is None:
            db.rollback()
            break
        handled += 1
    return handled


def run_forever(
    *,
    stop_event: Optional[threading.Event] = None,
    poll_seconds: Optional[float] = None,
    executors: Optional[Executors] = None,
) -> None:
    settings = get_settings()
    stop = stop_event or threading.Event()
    poll = float(poll_seconds if poll_seconds is not None else settings.executor_poll_seconds)
    logger.info("executor worker starting: poll=%ss lock_backend=%s", poll, settings.lock_backend)
    db = SessionLocal()
    try:
        try:
            recovered = recover_interrupted_runs(db)
            if recovered:
                logger.warning("recovered %s interrupted run(s) on startup", recovered)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            logger.error("startup recovery failed: %s", exc)
        # 回收阶段没有孤儿计划时不会 commit，这里显式结束只读事务，避免读视图冻结在启动时刻。
        db.rollback()
        while not stop.is_set():
            try:
                status = process_once(db, executors=executors)
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                logger.exception("poll cycle failed: %s", exc)
                status = None
            if status is not None:
                logger.info("run finished with status=%s", status)
                continue
            # 兜底：无论 process_once 从哪条路径空手而归，都在本轮结束读事务，下一轮取新快照。
            db.rollback()
            stop.wait(poll)
    finally:
        db.close()
        logger.info("executor worker stopped")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="DutyFlow M4 runbook executor worker")
    parser.add_argument("--loop", action="store_true", help="常驻轮询（默认行为，与 K8s Deployment command 对齐）")
    parser.add_argument("--once", action="store_true", help="消费当前队列后退出（与 --loop 互斥，--once 优先）")
    parser.add_argument("--max-runs", type=int, default=50, help="--once 时最多处理的计划数")
    parser.add_argument("--poll-seconds", type=float, default=None, help="轮询间隔秒数（默认取 EXECUTOR_POLL_SECONDS）")
    parser.add_argument("--log-level", default=None, help="日志级别（默认取 LOG_LEVEL）")
    return parser


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    settings = get_settings()
    level_name = (args.log_level or settings.log_level or "INFO").upper()
    logging.basicConfig(
        stream=sys.stdout,
        level=getattr(logging, level_name, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.once:
        db = SessionLocal()
        try:
            handled = run_once(db, max_runs=max(1, args.max_runs))
            print(f"[executor] handled {handled} run(s)")
            return 0
        finally:
            db.close()
    stop = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("received signal %s, stopping after current run", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    run_forever(stop_event=stop, poll_seconds=args.poll_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
