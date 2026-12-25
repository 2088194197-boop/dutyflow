"""market-query-svc：DutyFlow M2 告警链路演示用的合成行情服务。

数据纯合成（进程内随机生成），不接真实行情、不访问外部网络；仅用于演示
Prometheus HighLatency 告警与 Alertmanager -> DutyFlow webhook 链路。
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import time
import urllib.parse
import zlib
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Histogram, generate_latest

SERVICE_NAME = "market-query-svc"
DEFAULT_SYMBOL = "600519.SH"
LATENCY_MIN_MS = 0
LATENCY_MAX_MS = 5000


def _env_int(name: str, default: int, low: int, high: int) -> int:
    """读取整数环境变量并夹到 [low, high]；缺失或非法时回退默认值。"""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw, 10)
    except ValueError:
        return default
    return max(low, min(high, value))


# 发版标识：K8s 每次发布/回滚会改 Deployment env，Prometheus 按 release 区分告警组。
APP_VERSION = (os.getenv("APP_VERSION") or "compose").strip() or "compose"
# 启动时默认延迟（毫秒）：本地 Compose 默认 0；故障演练场景可在 K8s env 里设为 1200/1500。
DEFAULT_LATENCY_MS = _env_int("DEFAULT_LATENCY_MS", 0, LATENCY_MIN_MS, LATENCY_MAX_MS)

# 已知标的的合成基准价；未知标的用 crc32 派生稳定的合成基准价，绝不请求外部行情。
_SYNTHETIC_BASE_PRICES: dict[str, float] = {
    "600519.SH": 1688.00,
    "000001.SZ": 11.20,
    "000300.SH": 3950.00,
}

# 模块级全局延迟（毫秒）：POST /admin/latency 修改，/quote 每次读取快照后 await asyncio.sleep。
latency_ms: int = DEFAULT_LATENCY_MS

# 带 release 标签的直方图；只观测 /quote 的处理耗时（包含注入的 sleep）。
# /healthz、/metrics、/admin/* 不调用 observe，因此不计入。
# release 用于在多版本/回滚场景下让 Prometheus 告警按版本分组。
REQUEST_DURATION_SECONDS = Histogram(
    "http_request_duration_seconds",
    "Synthetic /quote request duration in seconds, including injected latency.",
    labelnames=("release",),
    buckets=(0.05, 0.1, 0.25, 0.5, 0.75, 0.8, 0.9, 1.0, 1.5, 2.0, 3.0, 5.0),
)

app = FastAPI(
    title=SERVICE_NAME,
    version="1.0.0",
    description="DutyFlow M2 合成行情演示服务（数据纯合成，不接真实行情）。",
)


def _utc_now_iso() -> str:
    """UTC ISO8601 时间戳，例如 2026-12-23T07:01:52.123Z。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _base_price(symbol: str) -> float:
    normalized = symbol.strip().upper()
    if normalized in _SYNTHETIC_BASE_PRICES:
        return _SYNTHETIC_BASE_PRICES[normalized]
    bucket = zlib.crc32(normalized.encode("utf-8")) % 4900
    return round(10.0 + bucket, 2)


def _synthetic_quote(symbol: str) -> dict[str, Any]:
    base = _base_price(symbol)
    move = random.uniform(-0.006, 0.006)  # 围绕基准价 ±0.6% 的纯合成随机波动
    return {
        "symbol": symbol.strip(),
        "price": round(base * (1.0 + move), 2),
        "change_pct": round(move * 100.0, 2),
    }


def _parse_latency_ms(raw: Any) -> Optional[int]:
    """把 query/form/JSON 里的 ms 解析成 0..5000 的整数；非法返回 None（由调用方回 400）。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float):
        if not raw.is_integer():
            return None
        value = int(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        value = int(text, 10)
    else:
        return None
    if value < LATENCY_MIN_MS or value > LATENCY_MAX_MS:
        return None
    return value


async def _latency_ms_from_body(request: Request) -> Any:
    """从 JSON body（{"ms": 900}）或 form body（ms=900）中读取 ms；读不到返回 None。"""
    content_type = request.headers.get("content-type", "").lower()
    if "multipart/form-data" in content_type:
        try:
            form = await request.form()
        except Exception:
            return None
        return form.get("ms")
    try:
        raw_body = await request.body()
    except Exception:
        return None
    if not raw_body:
        return None
    text = raw_body.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    payload: Any = None
    if "json" in content_type or text.startswith("{"):
        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            payload = None
    if isinstance(payload, dict):
        return payload.get("ms")
    if payload is not None:
        return None
    # 其余按 application/x-www-form-urlencoded 解析（例如 ms=900）。
    parsed = urllib.parse.parse_qs(text, keep_blank_values=True)
    values = parsed.get("ms")
    return values[0] if values else None


@app.get("/")
async def index() -> dict[str, Any]:
    """服务说明（不计入直方图）。"""
    return {
        "service": SERVICE_NAME,
        "version": APP_VERSION,
        "description": "合成行情演示服务：数据纯合成，不接真实行情、不访问外部网络。",
        "endpoints": {
            "healthz": "GET /healthz",
            "quote": "GET /quote?symbol=600519.SH",
            "get_latency": "GET /admin/latency",
            "set_latency": "POST /admin/latency?ms=900",
            "metrics": "GET /metrics",
        },
    }


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    """健康检查：不受延迟注入影响，不计入直方图。"""
    return {"status": "ok", "service": SERVICE_NAME, "version": APP_VERSION}


@app.get("/quote")
async def quote(symbol: str = Query(default=DEFAULT_SYMBOL)) -> dict[str, Any]:
    """合成行情查询；延迟注入通过 async sleep 实现，并发请求互不阻塞。"""
    started = time.perf_counter()
    delay_ms = latency_ms  # 快照：本次 sleep 与响应 latency_ms 保持一致
    if delay_ms > 0:
        await asyncio.sleep(delay_ms / 1000.0)
    requested_symbol = (symbol or "").strip() or DEFAULT_SYMBOL
    quote_payload = _synthetic_quote(requested_symbol)
    quote_payload["as_of"] = _utc_now_iso()
    quote_payload["latency_ms"] = delay_ms
    # 在请求处理内计时并 observe：耗时包含注入的 sleep；只有 /quote 计入直方图。
    REQUEST_DURATION_SECONDS.labels(release=APP_VERSION).observe(time.perf_counter() - started)
    return quote_payload


@app.get("/admin/latency")
async def get_latency() -> dict[str, int]:
    return {"latency_ms": latency_ms}


@app.post("/admin/latency")
async def set_latency(request: Request, ms: Optional[str] = Query(default=None)) -> Response:
    """设置注入延迟（0..5000ms）；ms 可来自 query（?ms=900）、form 或 JSON body。"""
    global latency_ms
    raw: Any = ms if ms is not None else await _latency_ms_from_body(request)
    value = _parse_latency_ms(raw)
    if value is None:
        return JSONResponse(
            status_code=400,
            content={"detail": f"ms must be an integer between {LATENCY_MIN_MS} and {LATENCY_MAX_MS}"},
        )
    latency_ms = value
    return JSONResponse(content={"latency_ms": latency_ms})


@app.get("/metrics")
async def metrics() -> Response:
    """Prometheus 文本格式指标；/metrics 自身不 observe，不计入直方图。"""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
