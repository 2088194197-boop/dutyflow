"""http.check 执行器：状态码 + 最慢耗时阈值 + 重试，全部样本写入执行记录。"""
from __future__ import annotations

import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from ..runbooks import ALLOWED_HTTP_PREFIXES
from .base import ScopeError

HTTP_TIMEOUT_FLOOR_SECONDS = 1.0
BODY_SNIPPET_BYTES = 512


def _fetch(url: str, timeout: float):
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "DutyFlow-Executor/1.0", "Accept": "*/*"},
    )
    started = time.perf_counter()
    status: Optional[int] = None
    error: Optional[str] = None
    body = b""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 0) or response.getcode())
            body = response.read(BODY_SNIPPET_BYTES)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            body = exc.read(BODY_SNIPPET_BYTES)
        except Exception:  # pragma: no cover - 读取错误响应体失败不影响判定
            body = b""
    except Exception as exc:  # 连接超时、DNS、拒绝连接等
        error = f"{type(exc).__name__}: {exc}"
    duration_ms = int(round((time.perf_counter() - started) * 1000))
    return status, duration_ms, error, body


def http_check(
    url: str,
    *,
    expect_status: int = 200,
    max_duration_ms: Optional[int] = None,
    attempts: int = 1,
    interval_ms: int = 500,
    request_timeout_seconds: float = 5.0,
) -> Dict[str, Any]:
    """执行一次带重试的 HTTP 校验，返回可序列化结果；ok=False 时由引擎判失败。"""
    target = str(url or "")
    # 执行器侧二次校验白名单：即使有人绕过 DSL 直接调用，也不能访问任意外部地址。
    if not target.startswith(ALLOWED_HTTP_PREFIXES):
        raise ScopeError(f"http.check target is not in the allowed list: {target!r}")
    attempts = max(1, min(int(attempts or 1), 10))
    interval_seconds = max(0.0, min(int(interval_ms or 0), 5000) / 1000.0)
    timeout = float(request_timeout_seconds)
    if max_duration_ms is not None:
        # 留一点网络余量：超时时间必须大于阈值，否则无法区分“慢”与“断”。
        timeout = max(HTTP_TIMEOUT_FLOOR_SECONDS, int(max_duration_ms) / 1000.0 + 1.0)

    samples: List[Dict[str, Any]] = []
    last_status: Optional[int] = None
    last_duration: Optional[int] = None
    last_error: Optional[str] = None
    ok = False
    started = time.perf_counter()
    for attempt in range(1, attempts + 1):
        status, duration_ms, error, _body = _fetch(target, timeout)
        status_ok = status == int(expect_status)
        duration_ok = max_duration_ms is None or (error is None and duration_ms <= int(max_duration_ms))
        attempt_ok = bool(status_ok and duration_ok)
        samples.append(
            {
                "attempt": attempt,
                "status": status,
                "duration_ms": duration_ms,
                "ok": attempt_ok,
                "error": error,
            }
        )
        last_status, last_duration, last_error = status, duration_ms, error
        if attempt_ok:
            ok = True
            break
        if attempt < attempts:
            time.sleep(interval_seconds)
    return {
        "ok": ok,
        "target": target,
        "expect_status": int(expect_status),
        "max_duration_ms": None if max_duration_ms is None else int(max_duration_ms),
        "attempts": len(samples),
        "status": last_status,
        "duration_ms": last_duration,
        "error": last_error,
        "samples": samples,
        "elapsed_ms": int(round((time.perf_counter() - started) * 1000)),
    }
