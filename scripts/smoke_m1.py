#!/usr/bin/env python3
"""DutyFlow M1 端到端验收脚本（仅用标准库，可在云主机或本机运行）。

用法：
  python3 scripts/smoke_m1.py                         # 默认访问 http://127.0.0.1:8080
  BASE_URL=http://127.0.0.1:8000 python3 scripts/smoke_m1.py   # 例如在 app 容器内执行
  DUTYFLOW_WEBHOOK_TOKEN=xxx python3 scripts/smoke_m1.py       # 若改过 webhook token

脚本会：检查 healthz/readyz；发两次相同告警验证第一次 accepted、第二次 duplicate；
核对事故详情、告警数、时间线、审计链；检查控制台页面与未授权 401；最后校验审计链。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8080").rstrip("/")


def _load_env_file() -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = ROOT / ".env"
    if not env_file.exists():
        return values
    for raw in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


_DOTENV = _load_env_file()
TOKEN = (
    os.getenv("DUTYFLOW_WEBHOOK_TOKEN")
    or os.getenv("WEBHOOK_TOKEN")
    or _DOTENV.get("WEBHOOK_TOKEN")
    or "dev-webhook-token"
)


class CheckFailure(RuntimeError):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise CheckFailure(message)


def request(
    method: str,
    path: str,
    *,
    body: dict | None = None,
    token: str | None = None,
    expected: int | tuple[int, ...] = 200,
) -> tuple[int, str, dict]:
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        text = exc.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as exc:
        raise CheckFailure(f"无法连接 {BASE_URL}{path}: {exc.reason}") from exc
    try:
        payload = json.loads(text) if text else {}
    except json.JSONDecodeError:
        payload = {}
    expected_codes = (expected,) if isinstance(expected, int) else expected
    if status not in expected_codes:
        raise CheckFailure(f"{method} {path} 期望 HTTP {expected_codes}，实际 {status}: {text[:300]}")
    return status, text, payload


def build_payload(run_id: str) -> dict:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    group_key = f"alertname=HighLatency,service=market-query-svc,run={run_id}"
    summary = "行情查询接口 P99 延迟超过 800ms"
    labels = {
        "alertname": "HighLatency",
        "service": "market-query-svc",
        "severity": "critical",
        "env": "demo",
        "run": run_id,
    }
    return {
        "version": "4",
        "groupKey": group_key,
        "status": "firing",
        "receiver": "dutyflow",
        "groupLabels": {"alertname": "HighLatency", "service": "market-query-svc"},
        "commonLabels": labels,
        "commonAnnotations": {"summary": summary, "description": "M1 验收脚本生成的模拟告警"},
        "externalURL": "http://alertmanager:9093",
        "alerts": [
            {
                "status": "firing",
                "labels": {**labels, "instance": "market-query-svc-7d9c:9102"},
                "annotations": {"summary": summary, "description": "M1 验收脚本生成的模拟告警"},
                "startsAt": now,
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus:9090/graph",
                "fingerprint": f"smoke-{run_id}",
            }
        ],
    }


def main() -> int:
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    print(f"DutyFlow M1 smoke test -> {BASE_URL} (run={run_id})")

    _, _, health = request("GET", "/healthz")
    check(health.get("status") == "ok", f"healthz 非 ok: {health}")
    print("[1/7] healthz ok")

    _, _, ready = request("GET", "/readyz")
    checks = ready.get("checks", {})
    check(ready.get("status") == "ok", f"readyz 非 ok: {ready}")
    check(checks.get("database") == "ok", f"数据库未就绪: {checks}")
    check(checks.get("dedupe") == "ok", f"去重存储未就绪: {checks}")
    print(f"[2/7] readyz ok (dedupe_backend={checks.get('dedupe_backend')})")

    payload = build_payload(run_id)
    _, _, first = request("POST", "/api/v1/webhooks/alertmanager", body=payload, token=TOKEN)
    check(first.get("status") == "accepted", f"首次告警应 accepted，实际 {first}")
    check(first.get("duplicate") is False, f"首次告警不应 duplicate: {first}")
    check(first.get("alerts_created") == 1, f"首次告警应创建 1 条 alert: {first}")
    incident_id = first.get("incident_id")
    incident_no = first.get("incident_no")
    check(isinstance(incident_id, int), f"缺少 incident_id: {first}")
    print(f"[3/7] first webhook accepted -> {incident_no} (id={incident_id})")

    _, _, second = request("POST", "/api/v1/webhooks/alertmanager", body=payload, token=TOKEN)
    check(second.get("duplicate") is True, f"重复告警应 duplicate=true: {second}")
    check(second.get("incident_id") == incident_id, f"重复告警不应新建事故: {second}")
    check(second.get("alerts_created") == 0, f"重复告警不应新增 alert: {second}")
    print("[4/7] duplicate webhook deduped (no new incident)")

    _, _, incidents = request("GET", "/api/v1/incidents")
    check(any(item.get("id") == incident_id for item in incidents), "事故列表未包含刚创建的事故")
    _, _, detail = request("GET", f"/api/v1/incidents/{incident_id}")
    check(detail.get("incident_no") == incident_no, f"事故详情编号不一致: {detail.get('incident_no')}")
    check(len(detail.get("alerts", [])) == 1, f"告警数应为 1: {len(detail.get('alerts', []))}")
    event_types = [event.get("event_type") for event in detail.get("events", [])]
    check("incident_created" in event_types and "alert_received" in event_types, f"时间线事件不完整: {event_types}")
    check(len(detail.get("audit", [])) >= 1, "事故详情缺少审计记录")
    check(detail["audit"][0].get("action") == "incident.created", "首条审计动作应为 incident.created")
    print(f"[5/7] incident detail ok (events={event_types}, audit={len(detail['audit'])})")

    status, page, _ = request("GET", "/")
    check(status == 200 and incident_no in page, "控制台首页未展示刚创建的事故编号")
    status, detail_page, _ = request("GET", f"/incidents/{incident_id}")
    check(status == 200 and incident_no in detail_page, "事故详情页未展示事故编号")
    check("审计链" in detail_page, "事故详情页缺少审计链区块")
    print("[6/7] console pages ok")

    if TOKEN:
        request("POST", "/api/v1/webhooks/alertmanager", body=payload, token=None, expected=401)
        request("POST", "/api/v1/webhooks/alertmanager", body=payload, token="wrong-token", expected=401)
    _, _, verify = request("GET", "/api/v1/audit/verify")
    check(verify.get("valid") is True, f"审计链校验失败: {verify}")
    check(verify.get("entries", 0) >= 1, f"审计链为空: {verify}")
    print(f"[7/7] audit chain valid (entries={verify.get('entries')}); unauthorized requests 401")

    print("M1 SMOKE PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CheckFailure as exc:
        print(f"M1 SMOKE FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
