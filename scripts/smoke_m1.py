#!/usr/bin/env python3
"""DutyFlow M1.5 端到端验收脚本（仅用标准库，可在云主机或本机运行）。

用法：
  python3 scripts/smoke_m1.py                         # 默认访问 http://127.0.0.1:8080，交互式输入值班员密码
  BASE_URL=http://127.0.0.1:8000 python3 scripts/smoke_m1.py   # 例如在 app 容器内执行
  DUTYFLOW_ADMIN_PASSWORD=xxx python3 scripts/smoke_m1.py       # 非交互环境：显式传入值班员密码
  DUTYFLOW_WEBHOOK_TOKEN=xxx python3 scripts/smoke_m1.py       # 若改过 webhook token

脚本会：检查 healthz/readyz；验证未登录时页面 303 跳登录、API 401；错误密码被拒；
登录后发两次相同告警验证 accepted / duplicate；核对事故详情、告警、时间线、审计链、
控制台首页与详情页；确认 webhook 无 token 仍 401；校验审计链；登出后重放旧 cookie 被拒。
"""
from __future__ import annotations

import getpass
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8080").rstrip("/")
SESSION_COOKIE = "dutyflow_session"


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
ADMIN_USERNAME = (
    os.getenv("DUTYFLOW_ADMIN_USERNAME")
    or _DOTENV.get("ADMIN_USERNAME")
    or "opsadmin"
)
ADMIN_PASSWORD_ENV = os.getenv("DUTYFLOW_ADMIN_PASSWORD") or ""


class CheckFailure(RuntimeError):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise CheckFailure(message)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return None so urllib raises HTTPError for 3xx instead of following it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def request(
    method: str,
    path: str,
    *,
    body: dict | None = None,
    form: dict | None = None,
    token: str | None = None,
    cookie: str | None = None,
    expected: int | tuple[int, ...] = 200,
    follow_redirects: bool = True,
    accept: str = "application/json",
):
    headers = {"Accept": accept}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if cookie:
        headers["Cookie"] = cookie

    req = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method=method)
    try:
        opener = urllib.request.urlopen if follow_redirects else _NO_REDIRECT_OPENER.open
        with opener(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read()
            resp_headers = resp.headers
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
        resp_headers = exc.headers
    except urllib.error.URLError as exc:
        raise CheckFailure(f"无法连接 {BASE_URL}{path}: {exc.reason}") from exc
    text = raw.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text) if text else {}
    except json.JSONDecodeError:
        payload = {}
    expected_codes = (expected,) if isinstance(expected, int) else expected
    if status not in expected_codes:
        raise CheckFailure(f"{method} {path} 期望 HTTP {expected_codes}，实际 {status}: {text[:300]}")
    return status, text, payload, resp_headers


def _session_cookie(headers) -> str:
    raw = headers.get("Set-Cookie", "") if headers is not None else ""
    if not raw:
        return ""
    return raw.split(";", 1)[0].strip()


def _resolve_admin_password() -> str:
    if ADMIN_PASSWORD_ENV:
        return ADMIN_PASSWORD_ENV
    try:
        password = getpass.getpass(f"输入 DutyFlow 值班员 {ADMIN_USERNAME} 的密码（不回显）: ")
    except (EOFError, KeyboardInterrupt):
        raise CheckFailure(
            "未获取到登录密码：请在终端交互式运行，或设置 DUTYFLOW_ADMIN_PASSWORD 环境变量"
        ) from None
    if not password:
        raise CheckFailure("登录密码为空；请在终端交互式运行，或设置 DUTYFLOW_ADMIN_PASSWORD")
    return password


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
    print(f"DutyFlow M1.5 smoke test -> {BASE_URL} (run={run_id})")

    # 1. 健康检查（公开）
    _, _, health, _ = request("GET", "/healthz")
    check(health.get("status") == "ok", f"healthz 非 ok: {health}")
    print("[1/10] healthz ok")

    # 2. 就绪检查（公开）
    _, _, ready, _ = request("GET", "/readyz")
    checks = ready.get("checks", {})
    check(ready.get("status") == "ok", f"readyz 非 ok: {ready}")
    check(checks.get("database") == "ok", f"数据库未就绪: {checks}")
    check(checks.get("dedupe") == "ok", f"去重存储未就绪: {checks}")
    print(f"[2/10] readyz ok (dedupe_backend={checks.get('dedupe_backend')})")

    # 3. 未登录拦截：页面 303 跳登录，API 401，登录页可访问
    _, _, _, root_headers = request(
        "GET", "/", accept="text/html", follow_redirects=False, expected=303
    )
    check(root_headers.get("Location") == "/login", "未登录访问 / 应 303 到 /login")
    _, _, _, detail_headers = request(
        "GET", "/incidents/1", accept="text/html", follow_redirects=False, expected=303
    )
    check(
        detail_headers.get("Location") == "/login?next=%2Fincidents%2F1",
        f"未登录访问详情页应带 next 跳登录，实际 {detail_headers.get('Location')!r}",
    )
    request("GET", "/api/v1/incidents", expected=401)
    request("GET", "/api/v1/audit/verify", expected=401)
    _, login_page, _, _ = request("GET", "/login", accept="text/html")
    check("值班员登录" in login_page, "登录页未渲染出登录表单")
    print("[3/10] anonymous gate ok (pages 303 -> /login, APIs 401, login page renders)")

    admin_password = _resolve_admin_password()

    # 4. 错误密码必须被拒且不下发 cookie
    _, wrong_text, _, wrong_headers = request(
        "POST",
        "/login",
        form={"username": ADMIN_USERNAME, "password": admin_password + "-wrong"},
        accept="text/html",
        follow_redirects=False,
        expected=401,
    )
    check("账号或密码不正确" in wrong_text, "错误密码未返回登录失败提示")
    check(not _session_cookie(wrong_headers), "错误密码不应下发会话 cookie")
    print("[4/10] wrong password rejected (401, no session cookie)")

    # 5. 正确登录：303 -> /，下发 HttpOnly 会话 cookie
    _, _, _, login_headers = request(
        "POST",
        "/login",
        form={"username": ADMIN_USERNAME, "password": admin_password, "next": "/"},
        accept="text/html",
        follow_redirects=False,
        expected=303,
    )
    check(login_headers.get("Location") == "/", "登录成功应 303 回到 /")
    raw_set_cookie = login_headers.get("Set-Cookie", "")
    check("httponly" in raw_set_cookie.lower(), "会话 cookie 缺少 HttpOnly")
    cookie_pair = _session_cookie(login_headers)
    check(cookie_pair.startswith(f"{SESSION_COOKIE}="), "登录响应未下发会话 cookie")
    print("[5/10] login ok (303 -> /, HttpOnly session cookie issued)")

    # 6. 首次告警 accepted
    payload = build_payload(run_id)
    _, _, first, _ = request("POST", "/api/v1/webhooks/alertmanager", body=payload, token=TOKEN)
    check(first.get("status") == "accepted", f"首次告警应 accepted，实际 {first}")
    check(first.get("duplicate") is False, f"首次告警不应 duplicate: {first}")
    check(first.get("alerts_created") == 1, f"首次告警应创建 1 条 alert: {first}")
    incident_id = first.get("incident_id")
    incident_no = first.get("incident_no")
    check(isinstance(incident_id, int), f"缺少 incident_id: {first}")
    print(f"[6/10] first webhook accepted -> {incident_no} (id={incident_id})")

    # 7. 重复告警去重
    _, _, second, _ = request("POST", "/api/v1/webhooks/alertmanager", body=payload, token=TOKEN)
    check(second.get("duplicate") is True, f"重复告警应 duplicate=true: {second}")
    check(second.get("incident_id") == incident_id, f"重复告警不应新建事故: {second}")
    check(second.get("alerts_created") == 0, f"重复告警不应新增 alert: {second}")
    print("[7/10] duplicate webhook deduped (no new incident)")

    # 8. 登录后 API 与页面可见
    _, _, incidents, _ = request("GET", "/api/v1/incidents", cookie=cookie_pair)
    check(any(item.get("id") == incident_id for item in incidents), "事故列表未包含刚创建的事故")
    _, _, detail, _ = request("GET", f"/api/v1/incidents/{incident_id}", cookie=cookie_pair)
    check(detail.get("incident_no") == incident_no, f"事故详情编号不一致: {detail.get('incident_no')}")
    check(len(detail.get("alerts", [])) == 1, f"告警数应为 1: {len(detail.get('alerts', []))}")
    event_types = [event.get("event_type") for event in detail.get("events", [])]
    check(
        "incident_created" in event_types and "alert_received" in event_types,
        f"时间线事件不完整: {event_types}",
    )
    check(len(detail.get("audit", [])) >= 1, "事故详情缺少审计记录")
    check(detail["audit"][0].get("action") == "incident.created", "首条审计动作应为 incident.created")

    _, page, _, _ = request("GET", "/", accept="text/html", cookie=cookie_pair)
    check("事故值班台" in page, "控制台首页未渲染新版值班台")
    check(incident_no in page, "控制台首页未展示刚创建的事故编号")
    _, detail_page, _, _ = request(
        "GET", f"/incidents/{incident_id}", accept="text/html", cookie=cookie_pair
    )
    check(incident_no in detail_page, "事故详情页未展示事故编号")
    check("审计链" in detail_page, "事故详情页缺少审计链区块")
    print(f"[8/10] authenticated API + console pages ok (events={event_types}, audit={len(detail['audit'])})")

    # 9. webhook 未授权仍 401；审计链校验
    if TOKEN:
        request("POST", "/api/v1/webhooks/alertmanager", body=payload, token=None, expected=401)
        request("POST", "/api/v1/webhooks/alertmanager", body=payload, token="wrong-token", expected=401)
    _, _, verify, _ = request("GET", "/api/v1/audit/verify", cookie=cookie_pair)
    check(verify.get("valid") is True, f"审计链校验失败: {verify}")
    check(verify.get("entries", 0) >= 2, f"审计链条目过少（应含登录+建档）: {verify}")
    print(
        f"[9/10] audit chain valid (entries={verify.get('entries')}); webhook without valid token 401"
    )

    # 10. 登出后旧 cookie 不可重放
    _, _, _, logout_headers = request(
        "GET", "/logout", accept="text/html", cookie=cookie_pair, follow_redirects=False, expected=303
    )
    check(logout_headers.get("Location") == "/login", "登出应 303 到 /login")
    _, _, _, replay_headers = request(
        "GET", "/", accept="text/html", cookie=cookie_pair, follow_redirects=False, expected=303
    )
    check(replay_headers.get("Location") == "/login", "登出后旧 cookie 仍可打开控制台（会话未撤销）")
    request("GET", "/api/v1/incidents", cookie=cookie_pair, expected=401)
    print("[10/10] logout revoked session; old cookie replay blocked (page 303, API 401)")

    print("M1 SMOKE PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CheckFailure as exc:
        print(f"M1 SMOKE FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
