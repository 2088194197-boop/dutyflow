import threading
import time
from typing import Dict, Optional, Protocol, Tuple

import redis

from .config import get_settings


class DedupeStore(Protocol):
    def claim(self, key: str, ttl_seconds: int) -> bool:
        ...

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        ...

    def get(self, key: str) -> Optional[str]:
        ...

    def release(self, key: str) -> None:
        ...

    def ping(self) -> bool:
        ...


class RedisDedupeStore:
    """Redis 告警去重：SET NX EX 原子抢占一个告警组窗口。"""

    def __init__(self, url: str) -> None:
        self._client = redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )

    def claim(self, key: str, ttl_seconds: int) -> bool:
        return bool(self._client.set(key, "1", nx=True, ex=ttl_seconds))

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        self._client.set(key, value, ex=ttl_seconds)

    def get(self, key: str) -> Optional[str]:
        return self._client.get(key)

    def release(self, key: str) -> None:
        self._client.delete(key)

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception:
            return False


class MemoryDedupeStore:
    """仅用于本地测试，进程内模拟 SET NX EX；生产默认走 Redis。"""

    def __init__(self) -> None:
        self._items: Dict[str, Tuple[str, float]] = {}
        self._lock = threading.Lock()

    def _purge(self, key: str) -> None:
        item = self._items.get(key)
        if item is not None and item[1] <= time.monotonic():
            self._items.pop(key, None)

    def claim(self, key: str, ttl_seconds: int) -> bool:
        with self._lock:
            self._purge(key)
            if key in self._items:
                return False
            self._items[key] = ("1", time.monotonic() + ttl_seconds)
            return True

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        with self._lock:
            self._items[key] = (value, time.monotonic() + ttl_seconds)

    def get(self, key: str) -> Optional[str]:
        with self._lock:
            self._purge(key)
            item = self._items.get(key)
            return item[0] if item is not None else None

    def release(self, key: str) -> None:
        with self._lock:
            self._items.pop(key, None)

    def ping(self) -> bool:
        return True


_store: Optional[DedupeStore] = None


def get_dedupe_store() -> DedupeStore:
    global _store
    if _store is None:
        settings = get_settings()
        if settings.dedupe_backend == "memory":
            _store = MemoryDedupeStore()
        else:
            _store = RedisDedupeStore(settings.redis_url)
    return _store


def reset_dedupe_store() -> None:
    """测试或配置热切换时重置；生产 M1 不需要调用。"""
    global _store
    _store = None
