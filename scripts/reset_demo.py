#!/usr/bin/env python3
"""DutyFlow M6 演示数据一键重置（在 app 容器内运行）。

把演示环境恢复到「干净、可复现」的起点：清空事故/告警/时间线/处置计划/审批/步骤/复盘/
导出/通知/审计链/冻结覆盖，重置审计链状态行与自增，清 Redis 的 dutyflow:* 键
（会话、告警去重、执行器锁），清空 RabbitMQ 两个队列的事件，并把 Compose 演示服务
的注入延迟归零；保留 users 与 schema_migrations（演示账号不重建）。

安全约束（重要）：
- 本脚本会不可逆地清空业务数据，必须显式加 --yes；不加只做提示并退出 2。
- 只应用于演示/测试环境。生产环境请勿执行；如误执行，用 scripts/backup_mysql.sh
  的备份或 /opt/dutyflow-backup/ 下的 mysqldump 恢复（见 docs/M6-DEMO-PLAYBOOK.md）。
- 清空 Redis 的 dutyflow:session:* 会让所有浏览器会话失效（需要重新登录），这是预期行为。

用法（在云主机 /opt/dutyflow，或本地开发环境）：
    # 只清空、不造数（在 app 容器内执行；推荐通过宿主机包装脚本）
    bash scripts/demo_reset.sh --yes --clean-only

    # 容器内直接执行（等价于上面 --clean-only）
    docker compose exec -T app python scripts/reset_demo.py --yes

    # 预演：只打印将删除的行数与步骤，不修改任何数据
    docker compose exec -T app python scripts/reset_demo.py --dry-run

    # 跳过某些外部组件（本地无 Redis/MQ/演示服务时）
    docker compose exec -T app python scripts/reset_demo.py --yes --skip-redis --skip-mq --skip-service

说明：
- DB 重置在单个事务内完成；审计链状态行重置为 GENESIS（last_hash=64 个 0、last_id=0、entries=0），
  因此重置后新事故的审计链从空链重新开始，audit/verify 仍然 valid。
- Redis / RabbitMQ / 演示服务不可用时只告警、不阻断 DB 重置（DB 是唯一事实来源）；
  但若 Redis 未清，旧会话、告警去重窗口与执行器锁可能残留。
- 本脚本不触碰 k3s / Nginx 入口；冻结覆盖在 freeze_overrides 表里，随 DB 重置一并清除。
  演示基线的 K8s 版本与维护页状态由 scripts/demo_seed.py 负责复位。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import delete, func, select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.audit import GENESIS_HASH, verify_audit_chain  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.models import (  # noqa: E402
    Alert,
    AuditChainState,
    AuditLog,
    EvidenceExport,
    FreezeOverride,
    Incident,
    IncidentEvent,
    IncidentPostmortem,
    Notification,
    RunbookApproval,
    RunbookRun,
    RunbookRunStep,
    User,
)
from app.timeutil import utcnow  # noqa: E402

# 删除顺序：子表 -> 父表。audit_logs 放在 incidents 之后（audit_logs.incident_id 为 SET NULL），
# 不能反过来先删 incidents 再删 audit_logs 时留下悬挂引用（MySQL 外键会阻止）。
WIPE_TABLES: Tuple[Tuple[str, Any], ...] = (
    ("notifications", Notification),
    ("evidence_exports", EvidenceExport),
    ("incident_postmortems", IncidentPostmortem),
    ("runbook_run_steps", RunbookRunStep),
    ("runbook_approvals", RunbookApproval),
    ("runbook_runs", RunbookRun),
    ("incident_events", IncidentEvent),
    ("alerts", Alert),
    ("incidents", Incident),
    ("audit_logs", AuditLog),
    ("freeze_overrides", FreezeOverride),
)
WIPE_TABLE_NAMES = tuple(name for name, _ in WIPE_TABLES)
KEEP_TABLES = ("users", "schema_migrations")
DEMO_SERVICE_BASE_DEFAULT = "http://market-query-svc:9102"
REDIS_KEY_PREFIX = "dutyflow:"


def mask_database_url(database_url: str) -> str:
    """隐藏连接串里的密码，只保留 scheme / 用户 / 主机 / 库名。"""
    return re.sub(r"://([^:/@]+):[^@]*@", r"://\1:***@", database_url)


def table_counts(db: Session) -> Dict[str, int]:
    """返回各业务表当前行数（用于 dry-run 与执行后核对）。"""
    counts: Dict[str, int] = {}
    for name, model in WIPE_TABLES:
        counts[name] = int(db.execute(select(func.count()).select_from(model)).scalar() or 0)
    return counts


def _reset_audit_state(db: Session) -> None:
    """把审计链状态行重置为创世状态；状态行缺失时重建（此时 audit_logs 已清空，重建安全）。"""
    row = db.get(AuditChainState, 1)
    if row is None:
        row = AuditChainState(id=1)
        db.add(row)
    row.last_hash = GENESIS_HASH
    row.last_id = 0
    row.entries = 0
    row.updated_at = utcnow()


def reset_database(db: Session) -> Dict[str, Any]:
    """单事务清空业务表并重置审计链状态；返回删除行数明细。"""
    before = table_counts(db)
    deleted: Dict[str, int] = {}
    for name, model in WIPE_TABLES:
        result = db.execute(delete(model))
        deleted[name] = int(result.rowcount or 0)
    _reset_audit_state(db)
    db.commit()
    return {"before": before, "deleted": deleted}


def _reset_auto_increment() -> List[str]:
    """重置自增起点：MySQL 上让新事故从 #1 开始；SQLite 清空表后 rowid 自然复用，无需处理。"""
    warnings: List[str] = []
    if engine.dialect.name != "mysql":
        return warnings
    for name in WIPE_TABLE_NAMES:
        try:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE " + name + " AUTO_INCREMENT = 1"))
        except Exception as exc:  # noqa: BLE001 - 自增重置是锦上添花，不应阻断重置
            warnings.append("重置 %s 自增失败：%s" % (name, exc))
    return warnings


def _group_redis_key(key: str) -> str:
    """把 dutyflow:* 键归到可读分组，便于报告清了多少会话/去重/锁。"""
    rest = key[len(REDIS_KEY_PREFIX):] if key.startswith(REDIS_KEY_PREFIX) else key
    if rest.startswith("session:"):
        return "dutyflow:session:*（登录会话）"
    if rest.startswith("alertgroup:"):
        return "dutyflow:alertgroup:*（告警去重窗口）"
    if rest.startswith("executor:lock:"):
        return "dutyflow:executor:lock:*（执行器锁）"
    return "dutyflow:other（其他）"


def clear_redis(redis_url: str, *, timeout: float = 3.0) -> Dict[str, Any]:
    """SCAN + DEL 清理 dutyflow:* 键；失败返回 error 而不抛异常（不阻断 DB 重置）。"""
    result: Dict[str, Any] = {"cleared": 0, "groups": {}, "error": None}
    try:
        import redis  # type: ignore
    except ImportError as exc:  # pragma: no cover - 镜像内已安装 redis
        result["error"] = "未安装 redis 客户端：%s" % exc
        return result
    try:
        client = redis.Redis.from_url(
            redis_url,
            socket_connect_timeout=timeout,
            socket_timeout=timeout,
            decode_responses=True,
        )
        client.ping()
        cursor = 0
        batch: List[str] = []
        groups: Dict[str, int] = {}
        total = 0
        while True:
            cursor, keys = client.scan(cursor=cursor, match=REDIS_KEY_PREFIX + "*", count=200)
            for key in keys:
                batch.append(key)
                group = _group_redis_key(key)
                groups[group] = groups.get(group, 0) + 1
            if len(batch) >= 200:
                total += int(client.delete(*batch) or 0)
                batch = []
            if int(cursor) == 0:
                break
        if batch:
            total += int(client.delete(*batch) or 0)
        result["cleared"] = total
        result["groups"] = groups
        try:
            client.close()
        except Exception:  # pragma: no cover - 关闭失败忽略
            pass
    except Exception as exc:  # noqa: BLE001 - 非致命：DB 已重置，Redis 残留仅记警告
        result["error"] = str(exc) or exc.__class__.__name__
    return result


def purge_rabbitmq(rabbitmq_url: str, *, timeout: float = 5.0) -> Dict[str, Any]:
    """清空 dutyflow 事件队列（notifications / incident.events），避免重置后旧事件再落通知。"""
    result: Dict[str, Any] = {"purged": {}, "error": None}
    try:
        import pika  # type: ignore
    except ImportError as exc:  # pragma: no cover - 镜像内已安装 pika
        result["error"] = "未安装 pika：%s" % exc
        return result
    connection = None
    try:
        from app.messaging import (  # noqa: WPS433 - 延迟导入，避免无 MQ 环境导入失败
            QUEUE_INCIDENT_EVENTS,
            QUEUE_NOTIFICATIONS,
            declare_topology,
        )

        params = pika.URLParameters(rabbitmq_url)
        params.socket_timeout = timeout
        params.blocked_connection_timeout = timeout
        connection = pika.BlockingConnection(params)
        channel = connection.channel()
        declare_topology(channel)
        for queue in (QUEUE_NOTIFICATIONS, QUEUE_INCIDENT_EVENTS):
            purged = channel.queue_purge(queue=queue)
            count = getattr(getattr(purged, "method", None), "message_count", 0)
            result["purged"][queue] = int(count or 0)
    except Exception as exc:  # noqa: BLE001 - 非致命
        result["error"] = str(exc) or exc.__class__.__name__
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:  # pragma: no cover
                pass
    return result


def reset_demo_service(base_url: str, *, timeout: float = 3.0) -> Dict[str, Any]:
    """把 Compose 演示服务（market-query-svc:9102）的运行期注入延迟归零；失败只告警。"""
    import json
    import urllib.error
    import urllib.request

    result: Dict[str, Any] = {"ok": False, "url": base_url, "error": None}
    url = base_url.rstrip("/") + "/admin/latency?ms=0"
    req = urllib.request.Request(url, data=b"", headers={"Accept": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            result["ok"] = resp.status == 200
            try:
                result["response"] = json.loads(body) if body else {}
            except ValueError:
                result["response"] = {}
    except Exception as exc:  # noqa: BLE001 - 本地开发可能没有 Compose 演示服务
        result["error"] = str(exc) or exc.__class__.__name__
    return result


def _redis_needed(settings: Any) -> bool:
    backends = (settings.dedupe_backend, settings.session_backend, settings.lock_backend)
    return any(str(item).strip().lower() == "redis" for item in backends)


def _print_plan(settings: Any, counts: Dict[str, int], args: argparse.Namespace) -> None:
    print("将要清空的业务表（保留 %s）：" % " / ".join(KEEP_TABLES))
    for name, _ in WIPE_TABLES:
        print("  %-22s %d 行" % (name, counts.get(name, 0)))
    if not args.skip_redis and _redis_needed(settings):
        print("Redis：SCAN %s* 并 DEL（会话 / 告警去重 / 执行器锁）" % REDIS_KEY_PREFIX)
    else:
        print("Redis：跳过（未启用 Redis 后端或 --skip-redis）")
    if not args.skip_mq and settings.messaging_backend == "rabbitmq":
        print("RabbitMQ：purge 队列 notifications、incident.events")
    else:
        print("RabbitMQ：跳过（MESSAGING_BACKEND=%s 或 --skip-mq）" % settings.messaging_backend)
    if not args.skip_service:
        print("Compose 演示服务：POST %s/admin/latency?ms=0" % args.demo_service_base.rstrip("/"))
    else:
        print("Compose 演示服务：跳过（--skip-service）")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="DutyFlow M6 演示数据一键重置（清空事故/审批/审计链，保留账号）",
    )
    parser.add_argument("--yes", action="store_true", help="确认执行不可逆清空（不加则只提示并退出 2）")
    parser.add_argument("--dry-run", action="store_true", help="只打印将清空的表/行数与步骤，不修改数据")
    parser.add_argument("--skip-redis", action="store_true", help="跳过 Redis dutyflow:* 清理")
    parser.add_argument("--skip-mq", action="store_true", help="跳过 RabbitMQ 队列清空")
    parser.add_argument("--skip-service", action="store_true", help="跳过 Compose 演示服务延迟归零")
    parser.add_argument(
        "--demo-service-base",
        default=DEMO_SERVICE_BASE_DEFAULT,
        help="Compose 演示服务地址（默认 %s）" % DEMO_SERVICE_BASE_DEFAULT,
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    db_url = settings.database_url
    redis_enabled = (not args.skip_redis) and _redis_needed(settings)
    mq_enabled = (not args.skip_mq) and settings.messaging_backend == "rabbitmq"
    service_enabled = not args.skip_service
    env_label = settings.environment

    print("DutyFlow 演示数据重置 -> DB: %s (env=%s)" % (mask_database_url(db_url), env_label), flush=True)

    if not args.yes and not args.dry_run:
        print(
            "[reset_demo] 需要 --yes 才会执行：将不可逆清空全部事故/告警/审批/导出/审计链与冻结覆盖，"
            "并清 Redis 会话/去重/执行锁、清 RabbitMQ 事件队列。",
            file=sys.stderr,
        )
        print("[reset_demo] 预览：python scripts/reset_demo.py --dry-run", file=sys.stderr)
        print("[reset_demo] 确认执行：bash scripts/demo_reset.sh --yes（或加 --clean-only 只清空不造数）", file=sys.stderr)
        return 2

    db = SessionLocal()
    try:
        counts = table_counts(db)
        _print_plan(settings, counts, args)

        if args.dry_run:
            print("[reset_demo] dry-run：未修改任何数据。")
            return 0

        started = utcnow()
        warnings: List[str] = []

        # 1) 先清 MQ：避免重置期间旧事件被 notifier 消费后落成通知（DB 重置事务会再清一次）。
        if mq_enabled:
            first = purge_rabbitmq(settings.rabbitmq_url)
            if first.get("error"):
                warnings.append("RabbitMQ 队列清空失败（不阻断）：%s" % first["error"])
            else:
                print("[reset_demo] RabbitMQ 已清空：" + ", ".join(
                    "%s=%d" % (k, v) for k, v in sorted(first["purged"].items())
                ))
        else:
            print("[reset_demo] 跳过 RabbitMQ（非 rabbitmq 后端或 --skip-mq）。")

        # 2) DB 清空 + 审计链状态行重置（单事务）。
        outcome = reset_database(db)
        deleted = outcome["deleted"]
        total_deleted = sum(deleted.values())
        print("[reset_demo] DB 已清空 %d 行：" % total_deleted)
        for name, _ in WIPE_TABLES:
            print("  %-22s -%d" % (name, deleted.get(name, 0)))
        print("[reset_demo] 审计链状态行已重置：entries=0, last_id=0, last_hash=GENESIS（%s...）" % GENESIS_HASH[:8])

        # 3) 再清一次 MQ：覆盖 DB 事务期间可能新入队的事件。
        if mq_enabled:
            second = purge_rabbitmq(settings.rabbitmq_url)
            if second.get("error"):
                warnings.append("RabbitMQ 二次清空失败（不阻断）：%s" % second["error"])
            elif any(second["purged"].values()):
                print("[reset_demo] RabbitMQ 二次清空：" + ", ".join(
                    "%s=%d" % (k, v) for k, v in sorted(second["purged"].items())
                ))

        # 4) 自增重置（MySQL）：让新事故/新计划从 #1 开始，便于演示时口播编号。
        warnings.extend(_reset_auto_increment())

        # 5) Redis：会话/去重/锁（清会话会让所有浏览器重新登录）。
        if redis_enabled:
            redis_result = clear_redis(settings.redis_url)
            if redis_result.get("error"):
                warnings.append("Redis 清理失败（不阻断；旧会话/去重/锁可能残留）：%s" % redis_result["error"])
            else:
                print("[reset_demo] Redis 已清理 %d 个键。" % redis_result["cleared"])
                for group, value in sorted(redis_result["groups"].items()):
                    print("  %-46s %d" % (group, value))
                print("[reset_demo] 提示：dutyflow:session:* 已清，所有浏览器会话失效，需要重新登录。")
        else:
            print("[reset_demo] 跳过 Redis（非 redis 后端或 --skip-redis）。")

        # 6) Compose 演示服务注入延迟归零。
        if service_enabled:
            svc = reset_demo_service(args.demo_service_base)
            if svc.get("ok"):
                print("[reset_demo] Compose 演示服务延迟已归零：POST %s/admin/latency?ms=0" % args.demo_service_base.rstrip("/"))
            else:
                warnings.append("演示服务延迟归零失败（不阻断）：%s" % (svc.get("error") or "unknown"))
        else:
            print("[reset_demo] 跳过 Compose 演示服务（--skip-service）。")

        # 7) 复核：审计链有效、账号保留。
        db.expire_all()
        valid, entries, broken_at, reason = verify_audit_chain(db)
        users = db.execute(select(User).order_by(User.id.asc())).scalars().all()
        print("[reset_demo] 复核：")
        print("  审计链：valid=%s, entries=%d, broken_at=%s%s" % (
            valid, entries, broken_at, ("，reason=" + str(reason)) if reason else ""
        ))
        print("  保留账号：%d 个 -> %s" % (
            len(users),
            ", ".join("%s(%s)" % (u.username, u.role) for u in users) or "（无，请运行 seed_users.py --demo）",
        ))
        if not valid:
            print("[reset_demo] 错误：重置后审计链校验未通过，请排查 audit_chain_state 与 audit_logs。", file=sys.stderr)
            return 1
        if not users:
            warnings.append("users 表为空：请运行 bash scripts/m3_prepare.sh 或 docker compose exec app python scripts/seed_users.py --demo")

        for warning in warnings:
            print("[reset_demo] 警告：" + warning, file=sys.stderr)
        elapsed = (utcnow() - started).total_seconds()
        print("[reset_demo] 完成（%.1fs）。下一步（宿主机）：python3 scripts/demo_seed.py 造演示基线；"
              "或 bash scripts/demo_reset.sh --yes 一步清空+造数。" % elapsed)
        return 0
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        print("[reset_demo] FAILED: %s" % exc, file=sys.stderr)
        print("[reset_demo] 提示：请确认数据库可达、migrate 已执行（python scripts/migrate.py）。", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
