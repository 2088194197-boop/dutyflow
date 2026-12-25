"""执行器分布式锁：Redis SET NX EX（生产）/ 进程内 dict（测试）。

锁只是「同一时刻只有一个 worker 碰这个 run」的第一道保险；真正防重复执行的是
数据库条件更新（status='execution_requested' → 'executing'，只有一行能成功）。
Redis 不可用时执行器拒绝领取任务（fail closed），不会在无锁状态下冒险执行。
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Dict, Optional, Tuple

from ..config import get_settings

LOCK_KEY_PREFIX = "dutyflow:executor:lock:"
REDIS_RELEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


class LockBackendError(RuntimeError):
    """锁后端不可用；worker 应跳过本轮而不是无锁执行。"""


class MemoryLockStore:
    """仅用于单进程测试/本地演示（SQLite 场景），不跨进程。"""

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._items: Dict[str, Tuple[str, float]] = {}

    def acquire(self, key: str, token: str, ttl_seconds: int) -> bool:
        now = time.monotonic()
        with self._mutex:
            current = self._items.get(key)
            if current is not None and current[1] > now:
                return False
            self._items[key] = (token, now + max(1, int(ttl_seconds)))
            return True

    def release(self, key: str, token: str) -> None:
        with self._mutex:
            current = self._items.get(key)
            if current is not None and current[0] == token:
                self._items.pop(key, None)

    def reset(self) -> None:
        with self._mutex:
            self._items.clear()

    def snapshot(self) -> Dict[str, str]:
        with self._mutex:
            return {key: value[0] for key, value in self._items.items()}


class RedisLockStore:
    def __init__(self, redis_url: str) -> None:
        self._redis_url = redis_url
        self._client: Any = None

    def _redis(self):
        if self._client is None:
            import redis

            self._client = redis.Redis.from_url(
                self._redis_url,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
        return self._client

    def acquire(self, key: str, token: str, ttl_seconds: int) -> bool:
        return bool(self._redis().set(key, token, nx=True, ex=max(1, int(ttl_seconds))))

    def release(self, key: str, token: str) -> None:
        try:
            self._redis().eval(REDIS_RELEASE_SCRIPT, 1, key, token)
        except Exception:  # 释放失败最多等 TTL 自动过期，不阻断主流程
            pass


_memory_store = MemoryLockStore()
_redis_store: Optional[RedisLockStore] = None


def reset_lock_store() -> None:
    """测试/重置：清空内存锁并丢弃 Redis 客户端缓存。"""
    global _redis_store
    _memory_store.reset()
    _redis_store = None


def get_lock_store(backend: Optional[str] = None):
    settings = get_settings()
    name = (backend or settings.lock_backend or "redis").strip().lower()
    if name == "memory":
        return _memory_store
    global _redis_store
    if _redis_store is None:
        _redis_store = RedisLockStore(settings.redis_url)
    return _redis_store


def lock_key(run_id: int) -> str:
    return f"{LOCK_KEY_PREFIX}{int(run_id)}"


def acquire_run_lock(
    run_id: int, *ttl_seconds: Any, backend: Optional[str] = None
) -> Tuple[bool, str]:
    """尝试获取 run 锁，返回 (是否拿到, 本次 token)；后端故障抛 LockBackendError。"""
    settings = get_settings()
    ttl = int(ttl_seconds[0]) if ttl_seconds and ttl_seconds[0] is not None else settings.executor_lock_ttl_seconds
    token = uuid.uuid4().hex
    store = get_lock_store(backend)
    try:
        acquired = bool(store.acquire(lock_key(run_id), token, ttl))
    except Exception as exc:
        raise LockBackendError(f"lock backend unavailable: {type(exc).__name__}: {exc}") from exc
    return acquired, token


def release_run_lock(run_id: int, token: str, *, backend: Optional[str] = None) -> None:
    store = get_lock_store(backend)
    try:
        store.release(lock_key(run_id), token)
    except Exception:
        pass
