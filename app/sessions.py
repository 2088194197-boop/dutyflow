"""Server-side session store for the single-operator console.

A random opaque session id lives in an HttpOnly cookie; the server keeps the
authoritative record in Redis (or an in-process store for tests/dev). Logout
deletes the record, so replaying a captured cookie no longer works.
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from typing import Dict, Optional, Protocol, Tuple

import redis

from .config import get_settings

logger = logging.getLogger(__name__)

SESSION_COOKIE = "dutyflow_session"
SESSION_KEY_PREFIX = "dutyflow:session:"
_SID_BYTES = 32


class SessionStoreError(RuntimeError):
    """Raised when the backing session store cannot be written."""


class SessionStore(Protocol):
    def create(self, username: str, password_fp: str, ttl_seconds: int) -> str:
        ...

    def resolve(self, sid: str, expected_username: str, expected_fp: str) -> Optional[str]:
        ...

    def revoke(self, sid: str) -> None:
        ...


def _new_sid() -> str:
    return secrets.token_urlsafe(_SID_BYTES)


def _encode(username: str, password_fp: str) -> str:
    return json.dumps([username, password_fp], ensure_ascii=False)


def _decode(raw: Optional[str]) -> Optional[Tuple[str, str]]:
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not isinstance(value[0], str)
        or not isinstance(value[1], str)
    ):
        return None
    return value[0], value[1]


class RedisSessionStore:
    """Redis-backed sessions: TTL is enforced by Redis, logout deletes the key."""

    def __init__(self, url: str) -> None:
        self._client = redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )

    def create(self, username: str, password_fp: str, ttl_seconds: int) -> str:
        sid = _new_sid()
        try:
            self._client.setex(
                SESSION_KEY_PREFIX + sid, ttl_seconds, _encode(username, password_fp)
            )
        except Exception as exc:  # redis.RedisError and socket errors
            logger.error("session store write failed: %s", exc)
            raise SessionStoreError("session store unavailable") from exc
        return sid

    def resolve(self, sid: str, expected_username: str, expected_fp: str) -> Optional[str]:
        if not sid or len(sid) > 256:
            return None
        try:
            raw = self._client.get(SESSION_KEY_PREFIX + sid)
        except Exception as exc:
            logger.warning("session store read failed; treating request as anonymous: %s", exc)
            return None
        value = _decode(raw)
        if value is None:
            return None
        username, password_fp = value
        if username != expected_username or password_fp != expected_fp:
            return None
        return username

    def revoke(self, sid: str) -> None:
        if not sid or len(sid) > 256:
            return
        try:
            self._client.delete(SESSION_KEY_PREFIX + sid)
        except Exception as exc:
            logger.warning("session store delete failed: %s", exc)


class MemorySessionStore:
    """Process-local store for tests and no-Docker local previews only."""

    def __init__(self) -> None:
        self._items: Dict[str, Tuple[str, float]] = {}
        self._lock = threading.Lock()

    def _purge(self, sid: str) -> None:
        item = self._items.get(sid)
        if item is not None and item[1] <= time.monotonic():
            self._items.pop(sid, None)

    def create(self, username: str, password_fp: str, ttl_seconds: int) -> str:
        sid = _new_sid()
        with self._lock:
            self._items[sid] = (_encode(username, password_fp), time.monotonic() + ttl_seconds)
        return sid

    def resolve(self, sid: str, expected_username: str, expected_fp: str) -> Optional[str]:
        if not sid or len(sid) > 256:
            return None
        with self._lock:
            self._purge(sid)
            item = self._items.get(sid)
        if item is None:
            return None
        value = _decode(item[0])
        if value is None:
            return None
        username, password_fp = value
        if username != expected_username or password_fp != expected_fp:
            return None
        return username

    def revoke(self, sid: str) -> None:
        with self._lock:
            self._items.pop(sid, None)


_store: Optional[SessionStore] = None


def get_session_store() -> SessionStore:
    global _store
    if _store is None:
        settings = get_settings()
        if settings.session_backend == "memory":
            _store = MemorySessionStore()
        else:
            _store = RedisSessionStore(settings.redis_url)
    return _store


def reset_session_store() -> None:
    """Reset the store singleton; used by tests between cases."""
    global _store
    _store = None
