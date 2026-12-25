import os
from dataclasses import dataclass
from functools import lru_cache

from dotenv import load_dotenv

# 本地 venv 运行时可从项目根目录 .env 读取；Docker Compose 直接注入环境变量。
load_dotenv()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))


@dataclass(frozen=True)
class Settings:
    app_name: str
    environment: str
    log_level: str
    database_url: str
    redis_url: str
    rabbitmq_url: str
    webhook_token: str
    alert_dedupe_ttl_seconds: int
    dedupe_backend: str
    admin_username: str
    admin_password_hash: str
    session_backend: str
    session_ttl_seconds: int
    cookie_secure: bool
    messaging_backend: str
    approval_ttl_seconds: int
    approval_quorum: int
    lock_backend: str
    executor_poll_seconds: int
    executor_lock_ttl_seconds: int
    k8s_namespace: str
    nginx_namespace: str
    nginx_configmap: str
    k8s_request_timeout_seconds: int


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(
        app_name=os.getenv("APP_NAME", "DutyFlow"),
        environment=os.getenv("APP_ENV", "dev"),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        database_url=os.getenv(
            "DATABASE_URL",
            "mysql+pymysql://dutyflow:dutyflow@127.0.0.1:3306/dutyflow?charset=utf8mb4",
        ),
        redis_url=os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
        rabbitmq_url=os.getenv(
            "RABBITMQ_URL", "amqp://dutyflow:dutyflow@127.0.0.1:5672/%2F"
        ),
        webhook_token=os.getenv("WEBHOOK_TOKEN", "dev-webhook-token"),
        alert_dedupe_ttl_seconds=_env_int("ALERT_DEDUPE_TTL_SECONDS", 300),
        dedupe_backend=os.getenv("DEDUPE_BACKEND", "redis").strip().lower() or "redis",
        admin_username=os.getenv("ADMIN_USERNAME", "").strip(),
        admin_password_hash=os.getenv("ADMIN_PASSWORD_HASH", "").strip(),
        session_backend=os.getenv("SESSION_BACKEND", "redis").strip().lower() or "redis",
        session_ttl_seconds=_clamp(_env_int("SESSION_TTL_SECONDS", 43200), 300, 604800),
        cookie_secure=_env_bool("COOKIE_SECURE", False),
        messaging_backend=os.getenv("MESSAGING_BACKEND", "rabbitmq").strip().lower() or "rabbitmq",
        approval_ttl_seconds=_clamp(_env_int("APPROVAL_TTL_SECONDS", 1800), 60, 86400),
        approval_quorum=_clamp(_env_int("APPROVAL_QUORUM", 2), 1, 3),
        lock_backend=os.getenv("LOCK_BACKEND", "redis").strip().lower() or "redis",
        executor_poll_seconds=_clamp(_env_int("EXECUTOR_POLL_SECONDS", 2), 1, 30),
        executor_lock_ttl_seconds=_clamp(_env_int("EXECUTOR_LOCK_TTL_SECONDS", 120), 30, 600),
        k8s_namespace=os.getenv("K8S_NAMESPACE", "dutyflow").strip() or "dutyflow",
        nginx_namespace=os.getenv("NGINX_NAMESPACE", "dutyflow").strip() or "dutyflow",
        nginx_configmap=os.getenv("NGINX_CONFIGMAP", "market-entry-conf").strip() or "market-entry-conf",
        k8s_request_timeout_seconds=_clamp(_env_int("K8S_REQUEST_TIMEOUT_SECONDS", 10), 2, 60),
    )
