#!/usr/bin/env python3
"""DutyFlow M2 延迟注入压测脚本（仅标准库，兼容 Python 3.9+）。

对演示行情服务 market-query-svc 做两件事：
1. POST /admin/latency?ms=<latency-ms> 注入合成延迟；
2. 用线程在 --seconds 秒内以 --concurrency 并发循环 GET /quote?symbol=600519.SH，
   统计成功/失败数；结束（未指定 --keep 时）POST /admin/latency?ms=0 复位延迟。

用法：
  python3 scripts/m2_trigger_latency.py
  python3 scripts/m2_trigger_latency.py --query-url http://127.0.0.1:9102 --latency-ms 900 --seconds 45 --concurrency 4
  python3 scripts/m2_trigger_latency.py --seconds 8 --concurrency 2

退出码：0 成功；1 压测期间有 /quote 请求失败（延迟已复位）；2 无法连接服务、延迟设置或复位失败。
脚本不会读取或打印任何密码、token。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

DEFAULT_QUERY_URL = "http://127.0.0.1:9102"
DEFAULT_LATENCY_MS = 900
DEFAULT_SECONDS = 45.0
DEFAULT_CONCURRENCY = 4
QUOTE_SYMBOL = "600519.SH"
REQUEST_TIMEOUT_SECONDS = 10.0
ADMIN_TIMEOUT_SECONDS = 10.0
LATENCY_MIN_MS = 0
LATENCY_MAX_MS = 5000


class TriggerError(RuntimeError):
    """可预期的连接/配置错误：打印清晰提示后以退出码 2 结束。"""


def _post_latency(base_url: str, ms: int) -> dict[str, Any]:
    """POST /admin/latency?ms=<ms>，校验 HTTP 2xx 且响应中的 latency_ms 与请求一致。"""
    url = f"{base_url}/admin/latency?ms={ms}"
    try:
        request = urllib.request.Request(url, data=b"", method="POST")
        with urllib.request.urlopen(request, timeout=ADMIN_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", 200)
            raw = response.read()
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        finally:
            exc.close()
        raise TriggerError(f"POST {url} 返回 HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise TriggerError(f"无法连接 {url}: {reason}") from exc
    text = raw.decode("utf-8", errors="replace")
    if status < 200 or status >= 300:
        raise TriggerError(f"POST {url} 返回 HTTP {status}: {text[:300]}")
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        raise TriggerError(f"POST {url} 返回的不是 JSON（HTTP {status}）: {text[:200]}") from None
    if not isinstance(payload, dict) or payload.get("latency_ms") != ms:
        raise TriggerError(f"POST {url} 响应与预期不一致（期望 latency_ms={ms}）: {text[:200]}")
    return payload


def _quote_worker(
    base_url: str,
    deadline: float,
    timeout: float,
    stop_event: threading.Event,
    stats: list[int],
) -> None:
    """在 deadline 前循环请求 /quote；stats 为 [成功数, 失败数]（每个线程独占，无需加锁）。"""
    url = f"{base_url}/quote?symbol={QUOTE_SYMBOL}"
    ok = 0
    failed = 0
    while not stop_event.is_set():
        if time.monotonic() >= deadline:
            break
        try:
            request = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(request, timeout=timeout) as response:
                response.read()
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as exc:
            exc.close()
            failed += 1
            continue
        except Exception:
            failed += 1
            continue
        if status == 200:
            ok += 1
        else:
            failed += 1
    stats[0] = ok
    stats[1] = failed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="向 market-query-svc 注入延迟并持续并发请求 /quote，用于触发 HighLatency 告警。",
    )
    parser.add_argument(
        "--query-url",
        default=DEFAULT_QUERY_URL,
        help=f"行情服务基础地址（默认 {DEFAULT_QUERY_URL}）",
    )
    parser.add_argument(
        "--latency-ms",
        type=int,
        default=DEFAULT_LATENCY_MS,
        help=f"注入延迟毫秒，范围 {LATENCY_MIN_MS}..{LATENCY_MAX_MS}（默认 {DEFAULT_LATENCY_MS}）",
    )
    parser.add_argument(
        "--seconds",
        type=float,
        default=DEFAULT_SECONDS,
        help=f"持续压测秒数（默认 {DEFAULT_SECONDS:g}）",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=f"并发线程数（默认 {DEFAULT_CONCURRENCY}）",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="结束时保留注入的延迟，不复位为 0",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    base_url = args.query_url.strip().rstrip("/")
    if not base_url:
        print("[ERROR] --query-url 不能为空", file=sys.stderr)
        return 2
    if not (LATENCY_MIN_MS <= args.latency_ms <= LATENCY_MAX_MS):
        print(
            f"[ERROR] --latency-ms 必须在 {LATENCY_MIN_MS}..{LATENCY_MAX_MS} 之间，当前为 {args.latency_ms}",
            file=sys.stderr,
        )
        return 2
    if not math.isfinite(args.seconds) or args.seconds <= 0:
        print(f"[ERROR] --seconds 必须是大于 0 的有限数字，当前为 {args.seconds}", file=sys.stderr)
        return 2
    if args.concurrency < 1:
        print(f"[ERROR] --concurrency 必须 >= 1，当前为 {args.concurrency}", file=sys.stderr)
        return 2

    try:
        applied = _post_latency(base_url, args.latency_ms)
    except TriggerError as exc:
        print(f"[ERROR] 设置延迟失败: {exc}", file=sys.stderr)
        return 2
    print(
        f"[m2_trigger_latency] 已注入延迟 {applied.get('latency_ms')}ms -> {base_url}"
        f"（持续 {args.seconds:g}s，并发 {args.concurrency}）",
        flush=True,
    )

    stop_event = threading.Event()
    started_at = time.monotonic()
    deadline = started_at + args.seconds
    stats_per_worker = [[0, 0] for _ in range(args.concurrency)]
    threads = [
        threading.Thread(
            target=_quote_worker,
            args=(base_url, deadline, REQUEST_TIMEOUT_SECONDS, stop_event, stats_per_worker[index]),
            name=f"quote-worker-{index + 1}",
            daemon=True,
        )
        for index in range(args.concurrency)
    ]
    interrupted = False
    started_threads: list[threading.Thread] = []
    try:
        for thread in threads:
            thread.start()
            started_threads.append(thread)
        for thread in started_threads:
            thread.join()
    except KeyboardInterrupt:
        interrupted = True
        stop_event.set()
        for thread in started_threads:
            thread.join()
    elapsed = time.monotonic() - started_at
    ok_count = sum(item[0] for item in stats_per_worker)
    failed_count = sum(item[1] for item in stats_per_worker)

    reset_state = "否（--keep）"
    reset_error: Optional[str] = None
    if not args.keep:
        try:
            _post_latency(base_url, 0)
            reset_state = "是"
        except TriggerError as exc:
            reset_state = "失败"
            reset_error = str(exc)

    print(
        f"[m2_trigger_latency] 摘要: 配置延迟={args.latency_ms}ms 持续={args.seconds:g}s 实际={elapsed:.1f}s"
        f" 并发={args.concurrency} 成功={ok_count} 失败={failed_count} 已复位={reset_state}",
        flush=True,
    )
    if args.keep:
        print(f"[m2_trigger_latency] --keep 已指定：保留注入延迟 {args.latency_ms}ms，未复位", flush=True)
    if reset_error is not None:
        print(f"[ERROR] 复位延迟失败: {reset_error}", file=sys.stderr)
        return 2
    if interrupted:
        print("[m2_trigger_latency] 已被用户中断（Ctrl-C）", file=sys.stderr)
        return 130
    if failed_count > 0:
        print(f"[ERROR] 压测期间有 {failed_count} 次 /quote 请求失败", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
