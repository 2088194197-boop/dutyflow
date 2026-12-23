"""RabbitMQ 事件总线（M2）：事故生命周期事件发布与队列拓扑。

设计取舍：
- 数据库是唯一事实来源；事件发布是 best-effort。发布失败只记 warning，不回滚业务。
- 消费者以 event_id 作为幂等键写入 notifications.event_key 唯一列，重复投递安全。
- 事件路由键就是 event_type（incident.created / incident.acknowledged / incident.resolved），
  队列用 incident.# 绑定，后续 M5 复盘回放可复用同一事件流。
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Dict, List, Optional, Protocol

import pika

from .config import get_settings
from .timeutil import utcnow

logger = logging.getLogger(__name__)

EXCHANGE_NAME = "dutyflow.events"
QUEUE_NOTIFICATIONS = "notifications"
QUEUE_INCIDENT_EVENTS = "incident.events"
ROUTING_KEY_PATTERN = "incident.#"
INCIDENT_EVENTS_TTL_MS = 24 * 60 * 60 * 1000

EVENT_INCIDENT_CREATED = "incident.created"
EVENT_INCIDENT_ACKNOWLEDGED = "incident.acknowledged"
EVENT_INCIDENT_RESOLVED = "incident.resolved"


def build_incident_event(
    event_type: str,
    *,
    incident_id: int,
    incident_no: str,
    title: str,
    service: Optional[str],
    severity: str,
    status: str,
    actor: str,
    message: str,
    note: Optional[str] = None,
    alert_count: Optional[int] = None,
    occurred_at=None,
) -> Dict[str, Any]:
    occurred = occurred_at or utcnow()
    return {
        "event_id": uuid.uuid4().hex,
        "event_type": event_type,
        "incident_id": incident_id,
        "incident_no": incident_no,
        "title": title,
        "service": service,
        "severity": severity,
        "status": status,
        "actor": actor,
        "message": message,
        "note": note,
        "alert_count": alert_count,
        "occurred_at": occurred.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


class EventPublisher(Protocol):
    def publish(self, event: Dict[str, Any]) -> None: ...


def declare_topology(channel) -> None:
    """声明交换机、队列与绑定；发布端与消费端都调用，重复声明幂等。"""
    channel.exchange_declare(exchange=EXCHANGE_NAME, exchange_type="topic", durable=True)
    channel.queue_declare(
        queue=QUEUE_INCIDENT_EVENTS,
        durable=True,
        arguments={"x-message-ttl": INCIDENT_EVENTS_TTL_MS},
    )
    channel.queue_bind(
        queue=QUEUE_INCIDENT_EVENTS, exchange=EXCHANGE_NAME, routing_key=ROUTING_KEY_PATTERN
    )
    channel.queue_declare(queue=QUEUE_NOTIFICATIONS, durable=True)
    channel.queue_bind(
        queue=QUEUE_NOTIFICATIONS, exchange=EXCHANGE_NAME, routing_key=ROUTING_KEY_PATTERN
    )


class RabbitMQEventPublisher:
    """每条事件短连接发布；M2 事件量很小，换取实现简单和断线自愈。"""

    def __init__(self, url: str):
        self.url = url

    def publish(self, event: Dict[str, Any]) -> None:
        params = pika.URLParameters(self.url)
        params.socket_timeout = 5
        params.blocked_connection_timeout = 5
        connection = pika.BlockingConnection(params)
        try:
            channel = connection.channel()
            declare_topology(channel)
            channel.basic_publish(
                exchange=EXCHANGE_NAME,
                routing_key=str(event["event_type"]),
                body=json.dumps(event, ensure_ascii=False).encode("utf-8"),
                properties=pika.BasicProperties(
                    content_type="application/json",
                    content_encoding="utf-8",
                    delivery_mode=2,
                    message_id=str(event["event_id"]),
                    type=str(event["event_type"]),
                ),
            )
        finally:
            try:
                connection.close()
            except Exception:
                logger.debug("closing AMQP connection failed; ignored", exc_info=True)


class MemoryEventPublisher:
    """测试与本地开发用：把事件留在内存列表里，便于断言。"""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def publish(self, event: Dict[str, Any]) -> None:
        self.events.append(json.loads(json.dumps(event, ensure_ascii=False)))

    def clear(self) -> None:
        self.events.clear()


_publisher: Optional[EventPublisher] = None


def get_event_publisher() -> EventPublisher:
    global _publisher
    if _publisher is None:
        settings = get_settings()
        if settings.messaging_backend == "memory":
            _publisher = MemoryEventPublisher()
        else:
            _publisher = RabbitMQEventPublisher(settings.rabbitmq_url)
    return _publisher


def reset_event_publisher() -> None:
    global _publisher
    _publisher = None


def emit_incident_event(
    event_type: str,
    *,
    incident_id: int,
    incident_no: str,
    title: str,
    service: Optional[str],
    severity: str,
    status: str,
    actor: str,
    message: str,
    note: Optional[str] = None,
    alert_count: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """发布事故事件；失败只记录 warning，绝不让 MQ 故障拖垮已提交的业务。"""
    event = build_incident_event(
        event_type,
        incident_id=incident_id,
        incident_no=incident_no,
        title=title,
        service=service,
        severity=severity,
        status=status,
        actor=actor,
        message=message,
        note=note,
        alert_count=alert_count,
    )
    try:
        get_event_publisher().publish(event)
    except Exception:
        logger.warning(
            "event publish failed (best-effort): event_type=%s incident_no=%s",
            event_type,
            incident_no,
            exc_info=True,
        )
        return None
    return event
