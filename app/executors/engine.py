"""M4 执行引擎：把一份已审批的 dry-run 计划真正落到 K8s / Nginx，并回写每一步证据。

状态流（worker 先 claim 成 executing，再调用这里）：
  executing → (step 步骤) → verifying → succeeded
                                  └→ failed（无回滚预案）
                                  └→ rollback 步骤 → rolled_back（回滚成功止损）
                                                    └→ failed（回滚也失败，需人工介入）

每一步（step / verify / rollback）都落 runbook_run_steps 并即时 commit，
前端 3 秒轮询即可看到执行进度；关键节点写审计链与事故时间线。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..audit import append_audit
from ..models import IncidentEvent, RunbookRun, RunbookRunStep
from ..services.runbook_workflow import (
    STATUS_EXECUTING,
    STATUS_FAILED,
    STATUS_ROLLED_BACK,
    STATUS_SUCCEEDED,
    STATUS_VERIFYING,
)
from ..timeutil import utcnow
from .base import ExecutorError, Executors, get_executors

logger = logging.getLogger(__name__)

EXECUTOR_ACTOR = "executor:dutyflow"

PHASE_STEP = "step"
PHASE_VERIFY = "verify"
PHASE_ROLLBACK = "rollback"

STEP_STATUS_PENDING = "pending"
STEP_STATUS_RUNNING = "running"
STEP_STATUS_SUCCEEDED = "succeeded"
STEP_STATUS_FAILED = "failed"
STEP_STATUS_SKIPPED = "skipped"


def _now(now=None):
    return now or utcnow()


def _target_for(action: str, params: Dict[str, Any]) -> str:
    if action in ("k8s.get_rollout", "k8s.rollout_undo"):
        return f"{params.get('namespace', 'dutyflow')}/{params.get('deployment', 'market-query-svc')}"
    if action in ("nginx.enable_maintenance", "nginx.disable_maintenance"):
        return f"upstream:{params.get('upstream', 'market-query-svc')}"
    if action == "http.check":
        return str(params.get("url", ""))[:255]
    return action[:255]


def _emit_event(db: Session, run: RunbookRun, event_type: str, message: str, now=None) -> None:
    db.add(
        IncidentEvent(
            incident_id=run.incident_id,
            event_type=event_type,
            message=message[:500],
            actor=EXECUTOR_ACTOR,
            payload_json={"run_no": run.run_no, "runbook_name": run.runbook_name, "executor": EXECUTOR_ACTOR},
            created_at=_now(now),
        )
    )


def _step_summary(step: RunbookRunStep) -> Dict[str, Any]:
    return {
        "step_id": step.step_id,
        "phase": step.phase,
        "action": step.action,
        "status": step.status,
        "target": step.target,
        "duration_ms": step.duration_ms,
        "error": step.error,
    }


def _compact_result(action: str, result: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(result, dict):
        return None
    if action == "k8s.get_rollout":
        keys = ("revision", "ready", "app_version", "default_latency_ms", "replicas", "ready_replicas")
    elif action == "k8s.rollout_undo":
        keys = ("from_revision", "to_revision", "new_revision", "ready", "app_version", "waited_seconds")
    elif action in ("nginx.enable_maintenance", "nginx.disable_maintenance"):
        keys = ("mode", "upstream", "expected_status", "configmap")
    elif action == "http.check":
        keys = ("ok", "status", "duration_ms", "max_duration_ms", "expect_status", "target")
    else:
        keys = tuple(list(result.keys())[:8])
    return {key: result.get(key) for key in keys if key in result}


def _revisions(steps: List[RunbookRunStep]) -> Optional[Dict[str, Any]]:
    out: Dict[str, Any] = {}
    for step in steps:
        result = step.result_json or {}
        if step.action == "k8s.get_rollout" and "revision" in result:
            out.setdefault("before", result.get("revision"))
        if step.action == "k8s.rollout_undo":
            if "from_revision" in result:
                out["from"] = result.get("from_revision")
            if "new_revision" in result:
                out["after"] = result.get("new_revision")
    return out or None


def _verification_summary(steps: List[RunbookRunStep]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for step in steps:
        if step.phase != PHASE_VERIFY:
            continue
        result = step.result_json or {}
        samples = result.get("samples") if isinstance(result, dict) else None
        if isinstance(samples, list) and len(samples) > 5:
            samples = samples[:5]
        out.append(
            {
                "step_id": step.step_id,
                "action": step.action,
                "status": step.status,
                "ok": result.get("ok") if isinstance(result, dict) else None,
                "url": step.target,
                "expect_status": result.get("expect_status") if isinstance(result, dict) else None,
                "max_duration_ms": result.get("max_duration_ms") if isinstance(result, dict) else None,
                "samples": samples,
                "error": step.error,
            }
        )
    return out


def _materialize_steps(db: Session, run: RunbookRun) -> List[RunbookRunStep]:
    existing = (
        db.execute(
            select(RunbookRunStep).where(RunbookRunStep.run_id == run.id).order_by(RunbookRunStep.seq.asc())
        )
        .scalars()
        .all()
    )
    if existing:
        return list(existing)
    snapshot = run.snapshot_json or {}
    created: List[RunbookRunStep] = []
    seq = 0
    for phase, key in ((PHASE_STEP, "steps"), (PHASE_VERIFY, "verification"), (PHASE_ROLLBACK, "rollback")):
        for item in snapshot.get(key) or []:
            if not isinstance(item, dict):
                continue
            seq += 1
            action = str(item.get("action") or "")[:64]
            params = item.get("params") if isinstance(item.get("params"), dict) else {}
            step = RunbookRunStep(
                run_id=run.id,
                seq=seq,
                phase=phase,
                step_id=str(item.get("id") or f"s{seq}")[:64],
                title=str(item.get("title") or action)[:128],
                action=action,
                status=STEP_STATUS_PENDING,
                target=_target_for(action, params),
                params_json=dict(params),
            )
            db.add(step)
            created.append(step)
    db.commit()
    return created


def _perform(action: str, params: Dict[str, Any], executors: Executors) -> Tuple[Dict[str, Any], bool, Optional[str]]:
    """执行单个动作，返回 (result, ok, error)。动作与参数已在 DSL 层白名单校验。"""
    if action == "k8s.get_rollout":
        result = executors.k8s.get_rollout(
            namespace=params.get("namespace", "dutyflow"),
            deployment=params.get("deployment", "market-query-svc"),
        )
        return result, True, None
    if action == "k8s.rollout_undo":
        result = executors.k8s.rollout_undo(
            namespace=params.get("namespace", "dutyflow"),
            deployment=params.get("deployment", "market-query-svc"),
            to_revision=params.get("to_revision", "previous"),
            wait_ready=bool(params.get("wait_ready", True)),
            wait_timeout_seconds=int(params.get("wait_timeout_seconds", 30)),
        )
        return result, True, None
    if action == "nginx.enable_maintenance":
        result = executors.nginx.enable_maintenance(
            upstream=params.get("upstream", "market-query-svc"),
            message=params.get("message", "") or "",
        )
        return result, True, None
    if action == "nginx.disable_maintenance":
        result = executors.nginx.disable_maintenance(
            upstream=params.get("upstream", "market-query-svc"),
        )
        return result, True, None
    if action == "http.check":
        result = executors.http(
            url=params.get("url"),
            expect_status=int(params.get("expect_status", 200)),
            max_duration_ms=params.get("max_duration_ms"),
            attempts=int(params.get("attempts", 1)),
            interval_ms=int(params.get("interval_ms", 500)),
        )
        ok = bool(result.get("ok"))
        return result, ok, None if ok else _http_error(result)
    raise ExecutorError("unsupported_action", f"执行器不支持动作：{action}")


def _http_error(result: Dict[str, Any]) -> str:
    status = result.get("status")
    expect = result.get("expect_status")
    max_ms = result.get("max_duration_ms")
    duration = result.get("duration_ms")
    samples = result.get("samples") or []
    if status is not None and expect is not None and status != expect:
        return f"期望 HTTP {expect}，实际 HTTP {status}（共尝试 {len(samples)} 次）"
    if max_ms is not None and duration is not None and duration > max_ms:
        return f"响应耗时 {duration}ms 超过阈值 {max_ms}ms（共尝试 {len(samples)} 次）"
    error = result.get("error")
    if error:
        return f"健康检查失败：{error}（共尝试 {len(samples)} 次）"
    return f"健康检查未通过（共尝试 {len(samples)} 次）"


def _execute_phase(
    db: Session,
    run: RunbookRun,
    phase: str,
    steps: List[RunbookRunStep],
    executors: Executors,
    now=None,
) -> Tuple[bool, Optional[str], Optional[str], List[RunbookRunStep]]:
    """按 seq 顺序执行某阶段的 pending 步骤；失败则把本阶段剩余步骤标 skipped。"""
    phase_steps = [step for step in steps if step.phase == phase]
    executed: List[RunbookRunStep] = []
    failure_reason: Optional[str] = None
    failure_step_id: Optional[str] = None
    for index, step in enumerate(phase_steps):
        if step.status != STEP_STATUS_PENDING:
            executed.append(step)
            continue
        step.status = STEP_STATUS_RUNNING
        step.started_at = _now(now)
        db.commit()
        started = time.perf_counter()
        result: Optional[Dict[str, Any]] = None
        ok = False
        error: Optional[str] = None
        try:
            result, ok, error = _perform(step.action, step.params_json or {}, executors)
        except ExecutorError as exc:
            ok = False
            error = str(exc)
            result = {"ok": False, "error": exc.message, "error_code": exc.code}
        except Exception as exc:  # noqa: BLE001 - 执行器任何异常都要落证据，不能吞掉
            ok = False
            error = f"{type(exc).__name__}: {exc}"
            result = {"ok": False, "error": error}
        duration_ms = int(round((time.perf_counter() - started) * 1000))
        step.finished_at = _now(now)
        step.duration_ms = duration_ms
        step.result_json = result if isinstance(result, dict) else {"value": result}
        if ok:
            step.status = STEP_STATUS_SUCCEEDED
            step.error = None
        else:
            step.status = STEP_STATUS_FAILED
            step.error = (error or "未知错误")[:500]
            failure_reason = step.error
            failure_step_id = step.step_id
        db.commit()
        executed.append(step)
        if not ok:
            for rest in phase_steps[index + 1 :]:
                if rest.status == STEP_STATUS_PENDING:
                    rest.status = STEP_STATUS_SKIPPED
                    rest.error = (rest.error or "前置步骤失败，未执行")[:500]
                    rest.finished_at = _now(now)
                    executed.append(rest)
            db.commit()
            break
    return failure_reason is None, failure_reason, failure_step_id, executed


def _skip_pending_steps(db: Session, steps: List[RunbookRunStep], *, now=None, reason: str = "前置步骤失败，未执行") -> None:
    """终结态前把未执行的 pending 步骤统一标 skipped，避免页面长时间显示「待执行」。"""
    changed = False
    for step in steps:
        if step.status == STEP_STATUS_PENDING:
            step.status = STEP_STATUS_SKIPPED
            step.error = (step.error or reason)[:500]
            step.finished_at = _now(now)
            changed = True
    if changed:
        db.commit()


def _audit(
    db: Session,
    action: str,
    run: RunbookRun,
    payload: Dict[str, Any],
) -> None:
    append_audit(
        db,
        action=action,
        actor=EXECUTOR_ACTOR,
        incident_id=run.incident_id,
        payload={"run_no": run.run_no, "runbook_name": run.runbook_name, **payload},
    )


def execute_claimed_run(
    db: Session,
    run: RunbookRun,
    *,
    executors: Optional[Executors] = None,
    now=None,
) -> str:
    """执行一个已被 claim 成 executing 的计划；返回最终状态。异常不向外抛，尽量落 failed/rolled_back。"""
    executors = executors or get_executors()
    snapshot = run.snapshot_json or {}
    rollback_defs = snapshot.get("rollback") or []
    steps = _materialize_steps(db, run)
    started_at = run.execution_started_at or _now(now)
    run.execution_started_at = started_at

    _audit(
        db,
        "runbook.execution_started",
        run,
        {
            "runbook_title": run.runbook_title,
            "runbook_version": run.runbook_version,"attempts": run.execution_attempts,
            "executor": EXECUTOR_ACTOR,
            "steps": [_step_summary(step) for step in steps],
        },
    )
    _emit_event(
        db,
        run,
        "runbook_execution_started",
        f"执行器已接管处置计划 {run.run_no}：{run.runbook_title}（第 {max(1, run.execution_attempts or 1)} 次尝试）",
        now=now,
    )
    db.commit()

    # ---- 1) 主步骤 ----
    ok, failure_reason, failure_step_id, _ = _execute_phase(db, run, PHASE_STEP, steps, executors, now=now)
    failure: Optional[Dict[str, Any]] = None
    if not ok:
        failure = {"phase": PHASE_STEP, "step_id": failure_step_id, "reason": failure_reason}

    # ---- 2) 验证步骤 ----
    if ok:
        run.status = STATUS_VERIFYING
        run.updated_at = _now(now)
        db.commit()
        ok, failure_reason, failure_step_id, _ = _execute_phase(db, run, PHASE_VERIFY, steps, executors, now=now)
        if not ok:
            failure = {"phase": PHASE_VERIFY, "step_id": failure_step_id, "reason": failure_reason}

    verification = _verification_summary(steps)
    revisions = _revisions(steps)
    if ok:
        finished = _now(now)
        run.status = STATUS_SUCCEEDED
        run.verification_passed = True
        run.execution_finished_at = finished
        run.execution_error = None
        run.executed_by = EXECUTOR_ACTOR
        run.updated_at = finished
        # 成功路径不会进入回滚阶段：把已物化但未触发的回滚步骤标为 skipped，
        # 避免执行回写与审计里出现「待执行」的回滚步骤；与终态/审计同一事务提交。
        for step in steps:
            if step.status == STEP_STATUS_PENDING:
                step.status = STEP_STATUS_SKIPPED
                step.error = (step.error or "未触发回滚（执行与验证均通过）")[:500]
                step.finished_at = finished
        _audit(
            db,
            "runbook.execution_succeeded",
            run,
            {
                "runbook_title": run.runbook_title,
                "attempts": run.execution_attempts,
                "executor": EXECUTOR_ACTOR,
                "steps": [_step_summary(step) for step in steps],
                "verification": verification,
                "revisions": revisions,
                "verification_passed": True,
            },
        )
        _emit_event(
            db,
            run,
            "runbook_execution_succeeded",
            f"处置计划 {run.run_no} 执行完成并通过验证：{run.runbook_title}；请回到事故页确认止损后标记恢复",
            now=now,
        )
        db.commit()
        logger.info("run %s succeeded (attempts=%s)", run.run_no, run.execution_attempts)
        return STATUS_SUCCEEDED

    # ---- 3) 失败：尝试回滚止损 ----
    reason = (failure or {}).get("reason") or "执行失败"
    if rollback_defs:
        run.execution_error = reason[:1000]
        run.updated_at = _now(now)
        _audit(
            db,
            "runbook.rollback_started",
            run,
            {
                "runbook_title": run.runbook_title,
                "failure": failure,
                "rollback_steps": [_step_summary(step) for step in steps if step.phase == PHASE_ROLLBACK],
            },
        )
        _emit_event(
            db,
            run,
            "runbook_rollback_started",
            f"处置计划 {run.run_no} 执行未通过，开始执行回滚止损步骤（{len(rollback_defs)} 步）：{run.runbook_title}",
            now=now,
        )
        db.commit()
        rb_ok, rb_reason, rb_step_id, _ = _execute_phase(db, run, PHASE_ROLLBACK, steps, executors, now=now)
        _skip_pending_steps(db, steps, now=now)
        verification = _verification_summary(steps)
        finished = _now(now)
        rollback_summary = {
            "ok": rb_ok,
            "steps": [_step_summary(step) for step in steps if step.phase == PHASE_ROLLBACK],
            "reason": rb_reason,
        }
        if rb_ok:
            run.status = STATUS_ROLLED_BACK
            run.verification_passed = False if (failure or {}).get("phase") == PHASE_VERIFY else None
            run.rolled_back_at = finished
            run.rollback_reason = reason[:300]
            run.execution_error = reason[:1000]
            run.execution_finished_at = finished
            run.executed_by = EXECUTOR_ACTOR
            run.updated_at = finished
            _audit(
                db,
                "runbook.execution_rolled_back",
                run,
                {
                    "runbook_title": run.runbook_title,
                    "attempts": run.execution_attempts,
                    "executor": EXECUTOR_ACTOR,
                    "failure": failure,
                    "steps": [_step_summary(step) for step in steps],
                    "verification": verification,
                    "rollback": rollback_summary,
                    "revisions": revisions,
                    "rolled_back_at": finished.isoformat(timespec="seconds") + "Z",
                },
            )
            _emit_event(
                db,
                run,
                "runbook_rollback_succeeded",
                f"回滚止损步骤已执行完成：{run.runbook_title}",
                now=now,
            )
            _emit_event(
                db,
                run,
                "runbook_execution_rolled_back",
                f"处置计划 {run.run_no} 验证未通过，已自动回滚止损；事故保持打开，请人工确认现场后再处置",
                now=now,
            )
            db.commit()
            logger.warning("run %s rolled back: %s", run.run_no, reason)
            return STATUS_ROLLED_BACK

        # 回滚也失败：failed，必须人工介入
        combined = f"{reason}；回滚止损也失败：{rb_reason or '未知错误'}"
        run.status = STATUS_FAILED
        run.verification_passed = False if (failure or {}).get("phase") == PHASE_VERIFY else None
        run.execution_error = combined[:1000]
        run.execution_finished_at = finished
        run.executed_by = EXECUTOR_ACTOR
        run.updated_at = finished
        _audit(
            db,
            "runbook.execution_failed",
            run,
            {
                "runbook_title": run.runbook_title,
                "attempts": run.execution_attempts,
                "executor": EXECUTOR_ACTOR,
                "failure": failure,
                "steps": [_step_summary(step) for step in steps],
                "verification": verification,
                "rollback": rollback_summary,
                "revisions": revisions,
                "rollback_failed": True,
            },
        )
        _emit_event(
            db,
            run,
            "runbook_rollback_failed",
            f"回滚止损步骤执行失败（{rb_step_id or '?'}）：{(rb_reason or '未知错误')[:160]}；需要人工立即介入",
            now=now,
        )
        _emit_event(
            db,
            run,
            "runbook_execution_failed",
            f"处置计划 {run.run_no} 执行失败，且回滚止损未成功：请立即人工处置",
            now=now,
        )
        db.commit()
        logger.error("run %s failed and rollback failed: %s", run.run_no, combined)
        return STATUS_FAILED

    # 无回滚预案（例如只读排查）：直接 failed
    _skip_pending_steps(db, steps, now=now)
    verification = _verification_summary(steps)
    finished = _now(now)
    run.status = STATUS_FAILED
    run.verification_passed = False if (failure or {}).get("phase") == PHASE_VERIFY else None
    run.execution_error = reason[:1000]
    run.execution_finished_at = finished
    run.executed_by = EXECUTOR_ACTOR
    run.updated_at = finished
    _audit(
        db,
        "runbook.execution_failed",
        run,
        {
            "runbook_title": run.runbook_title,
            "attempts": run.execution_attempts,
            "executor": EXECUTOR_ACTOR,
            "failure": failure,
            "steps": [_step_summary(step) for step in steps],
            "verification": verification,
            "revisions": revisions,
        },
    )
    _emit_event(
        db,
        run,
        "runbook_execution_failed",
        f"处置计划 {run.run_no} 执行失败：{reason[:160]}",
        now=now,
    )
    db.commit()
    logger.warning("run %s failed: %s", run.run_no, reason)
    return STATUS_FAILED


def mark_interrupted_run(
    db: Session,
    run: RunbookRun,
    *,
    reason: str = "执行器重启或执行中断，已标记失败；请确认现场后重新生成计划并走四眼审批",
    now=None,
) -> str:
    """worker 启动时回收「executing/verifying 但已不在运行」的孤儿计划（单副本 Recreate 部署会触发）。"""
    finished = _now(now)
    steps = (
        db.execute(
            select(RunbookRunStep).where(RunbookRunStep.run_id == run.id).order_by(RunbookRunStep.seq.asc())
        )
        .scalars()
        .all()
    )
    for step in steps:
        if step.status in (STEP_STATUS_PENDING, STEP_STATUS_RUNNING):
            step.status = STEP_STATUS_FAILED if step.status == STEP_STATUS_RUNNING else STEP_STATUS_SKIPPED
            step.error = (step.error or "执行器中断")[:500]
            step.finished_at = finished
    run.status = STATUS_FAILED
    run.execution_error = reason[:1000]
    run.execution_finished_at = finished
    run.executed_by = EXECUTOR_ACTOR
    run.updated_at = finished
    _audit(
        db,
        "runbook.execution_failed",
        run,
        {
            "runbook_title": run.runbook_title,
            "attempts": run.execution_attempts,
            "executor": EXECUTOR_ACTOR,
            "interrupted": True,
            "reason": reason,
            "steps": [_step_summary(step) for step in steps],
        },
    )
    _emit_event(
        db,
        run,
        "runbook_execution_failed",
        f"处置计划 {run.run_no} 执行被中断（执行器重启），已标记失败；请重新生成计划并走四眼审批",
        now=now,
    )
    db.commit()
    logger.warning("run %s marked interrupted: %s", run.run_no, reason)
    return STATUS_FAILED
