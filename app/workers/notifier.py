"""DutyFlow notifier 消费者（M2）。

从 RabbitMQ 的 notifications 队列消费 incident.* 事件：
- 以 event_id 作为 event_key 幂等落库到 notifications（MySQL 唯一约束兜底）；
- 打印「【模拟值班群】」通知行，模拟值班群消息；
- 手动 ack：只有落库成功后才确认消息；失败 nack 重新入队，重启后可续消费；
- SIGTERM/SIGINT 优雅退出，断线自动重连。

本地调试：
    python -m app.workers.notifier          # 常驻消费
    python -m app.workers.notifier --once   # 抽干当前队列后退出（排查用）
"""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import time
from typing import Any, Dict, Optional

import pika
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import SessionLocal
from ..messaging import EXCHANGE_NAME, QUEUE_NOTIFICATIONS, declare_topology
from ..models import Incident, Notification
from ..timeutil import utcnow

logger = logging.getLogger("dutyflow.notifier")

CHANNEL = "simulated-oncall"

EVENT_LABELS = {
    "incident.created": "新事故建档",
    "incident.acknowledged": "值班员确认接手",
    "incident.resolved": "事故恢复闭环",
}


def format_oncall_message(event: Dict[str, Any], max_len: int = 500) -> str:
    """拼出模拟值班群通知文案。"""
    event_type = str(event.get("event_type") or "incident.event")
    label = EVENT_LABELS.get(event_type, event_type)
    body = str(event.get("message") or "").strip()
    if not body:
        body = f"{label}：{event.get('incident_no') or '-'}"
    actor = str(event.get("actor") or "-")
    service = str(event.get("service") or "-")
    severity = str(event.get("severity") or "-")
    text = f"【模拟值班群】{body}｜级别 {severity}｜服务 {service}｜操作者 {actor}"
    return text[:max_len]


def _existing_notification(db: Session, event_key: str) -> Optional[Notification]:
    return (
        db.execute(select(Notification).where(Notification.event_key == event_key))
        .scalars()
        .first()
    )


def process_event(db: Session, event: Dict[str, Any]) -> Optional[Notification]:
    """幂等处理一条事件：写 notifications 并打印模拟值班群通知。"""
    if not isinstance(event, dict):
        logger.warning("drop non-dict event: %r", event)
        return None
    event_key = str(event.get("event_id") or "").strip()[:64]
    event_type = str(event.get("event_type") or "").strip()[:64]
    if not event_key or not event_type:
        logger.warning("drop event without event_id/event_type: %r", event)
        return None

    existing = _existing_notification(db, event_key)
    if existing is not None:
        logger.info("duplicate event skipped: event_key=%s id=%s", event_key, existing.id)
        return existing

    incident_id: Optional[int] = None
    raw_incident_id = event.get("incident_id")
    if isinstance(raw_incident_id, int) and db.get(Incident, raw_incident_id) is not None:
        incident_id = raw_incident_id
    incident_no = str(event.get("incident_no") or "")[:32] or None
    message = format_oncall_message(event)
    payload = {
        "event_id": event_key,
        "event_type": event_type,
        "incident_id": incident_id,
        "incident_no": incident_no,
        "title": str(event.get("title") or "")[:200],
        "service": str(event.get("service") or "")[:64],
        "severity": str(event.get("severity") or "")[:16],
        "status": str(event.get("status") or "")[:16],
        "actor": str(event.get("actor") or "")[:64],
        "message": str(event.get("message") or "")[:500],
        "note": (str(event.get("note"))[:300] if event.get("note") is not None else None),
        "occurred_at": event.get("occurred_at"),
    }
    notification = Notification(
        event_key=event_key,
        event_type=event_type,
        incident_id=incident_id,
        incident_no=incident_no,
        channel=CHANNEL,
        message=message,
        payload_json=payload,
        created_at=utcnow(),
    )
    db.add(notification)
    try:
        db.commit()
    except IntegrityError:
        # 并发消费者或重复投递：唯一约束兜底，读回已有记录即可。
        db.rollback()
        existing = _existing_notification(db, event_key)
        if existing is not None:
            logger.info("duplicate event raced; kept existing id=%s", existing.id)
            return existing
        raise
    except Exception:
        db.rollback()
        raise

    logger.info("%s", message)
    logger.info(
        "notification stored: id=%s event_key=%s event_type=%s incident=%s",
        notification.id,
        event_key,
        event_type,
        incident_no or "-",
    )
    return notification


def _connect(rabbitmq_url: str) -> pika.BlockingConnection:
    params = pika.URLParameters(rabbitmq_url)
    params.socket_timeout = 5
    params.blocked_connection_timeout = 5
    params.heartbeat = 30
    return pika.BlockingConnection(params)


def _handle_body(channel: Any, delivery_tag: Any, body: bytes) -> bool:
    try:
        event = json.loads(body.decode("utf-8"))
    except Exception:
        logger.error("dropping malformed notification message: %r", body[:200])
        channel.basic_ack(delivery_tag=delivery_tag)
        return False

    db = SessionLocal()
    try:
        process_event(db, event)
    except Exception:
        logger.exception("failed to process notification; message will be requeued")
        try:
            db.rollback()
        except Exception:
            pass
        time.sleep(1.0)
        channel.basic_nack(delivery_tag=delivery_tag, requeue=True)
        return False
    finally:
        db.close()
    channel.basic_ack(delivery_tag=delivery_tag)
    return True


def run_forever(rabbitmq_url: str, *, stop_event: Optional[threading.Event] = None, reconnect_delay: float = 3.0) -> None:
    """常驻消费：断线重连，收到 stop_event 后优雅退出。"""
    stop_event = stop_event or threading.Event()
    while not stop_event.is_set():
        connection = None
        try:
            connection = _connect(rabbitmq_url)
            channel = connection.channel()
            declare_topology(channel)
            channel.basic_qos(prefetch_count=10)
            logger.info("notifier consuming queue=%s exchange=%s", QUEUE_NOTIFICATIONS, EXCHANGE_NAME)
            for method, _properties, body in channel.consume(
                QUEUE_NOTIFICATIONS, inactivity_timeout=1.0
            ):
                if method is None:
                    if stop_event.is_set():
                        break
                    continue
                _handle_body(channel, method.delivery_tag, body)
                if stop_event.is_set():
                    break
            try:
                channel.cancel()
            except Exception:
                pass
            connection.close()
            connection = None
            if stop_event.is_set():
                break
        except Exception as exc:
            if stop_event.is_set():
                break
            logger.warning("notifier connection lost (%s); retrying in %.0fs", exc, reconnect_delay)
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
            stop_event.wait(reconnect_delay)
    logger.info("notifier stopped")


def run_once(rabbitmq_url: str, *, max_messages: int = 200) -> Dict[str, int]:
    """抽干当前 notifications 队列后退出（排查/验收辅助）。"""
    connection = _connect(rabbitmq_url)
    processed = 0
    skipped = 0
    try:
        channel = connection.channel()
        declare_topology(channel)
        while processed + skipped < max_messages:
            method, _properties, body = channel.basic_get(QUEUE_NOTIFICATIONS, auto_ack=False)
            if method is None:
                break
            if _handle_body(channel, method.delivery_tag, body):
                processed += 1
            else:
                skipped += 1
    finally:
        try:
            connection.close()
        except Exception:
            pass
    return {"processed": processed, "skipped": skipped}


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="DutyFlow simulated on-call notifier")
    parser.add_argument("--once", action="store_true", help="drain the notifications queue and exit")
    args = parser.parse_args(argv)
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    if args.once:
        result = run_once(settings.rabbitmq_url)
        logger.info("notifier drain finished: %s", result)
        return 0

    stop_event = threading.Event()

    def _request_stop(signum: int, _frame: Any) -> None:
        logger.info("received signal %s; shutting down after in-flight message", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    run_forever(settings.rabbitmq_url, stop_event=stop_event)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

