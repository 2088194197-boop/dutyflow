#!/usr/bin/env python3
"""DutyFlow M2 端到端验收脚本（仅标准库，可在云主机或本机运行）。

覆盖内容：
- M2 新接口的登录保护：通知列表 401、处置 API 401、表单处置 303 跳登录；
- 事故值班状态机：open -> acknowledged -> resolved、重复操作 409、操作者取自登录会话；
- M2 通知链路：RabbitMQ -> notifier 消费者幂等落库 notifications，可在 API 中查到；
- 真实告警链路（默认开启）：m2_trigger_latency.py 注入 900ms 延迟 -> Prometheus HighLatency
  -> Alertmanager -> webhook -> 自动建单；再用浏览器表单完成确认接手 / 标记恢复；
  延迟停止后等待告警恢复（alert_resolved），事故保持已闭环；
- 审计链校验、登出后旧 cookie 失效。

用法（在项目根目录，云主机 /opt/dutyflow）：
  python3 scripts/smoke_m2.py                       # 全量验收（约 2~3 分钟，包含真实告警链路）
  python3 scripts/smoke_m2.py --skip-alert          # 跳过真实告警触发（只验证 API/状态机/通知）
  python3 scripts/smoke_m2.py --skip-alert --skip-queue-check   # 本机无 MQ 的快速自检
  BASE_URL=http://127.0.0.1:8080 python3 scripts/smoke_m2.py
  DUTYFLOW_ADMIN_PASSWORD=xxx python3 scripts/smoke_m2.py       # 非交互环境传值班员密码

说明：
- 通知校验需要 notifier 容器在运行且 RabbitMQ 正常；本机无 MQ 时用 --skip-queue-check。
- 真实告警链路需要 docker compose 中的 market-query-svc / prometheus / alertmanager 正常，
  且 deploy/alertmanager/webhook_token 与 .env 的 WEBHOOK_TOKEN 一致（scripts/m2_prepare.sh）。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8080").rstrip("/")
SESSION_COOKIE = "dutyflow_session"

ALERT_TITLE_FRAGMENT = "行情查询接口 P99 延迟超过 800ms"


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


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    text = (value or "").strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class _NoRedirect(urllib.request.HTTPRedirectHandler):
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
    headers: dict | None = None,
    expected: int | tuple[int, ...] = 200,
    follow_redirects: bool = True,
    accept: str = "application/json",
    timeout: int = 20,
):
    req_headers = {"Accept": accept}
    if headers:
        req_headers.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    if form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        req_headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token is not None:
        req_headers["Authorization"] = f"Bearer {token}"
    if cookie:
        req_headers["Cookie"] = cookie

    req = urllib.request.Request(BASE_URL + path, data=data, headers=req_headers, method=method)
    try:
        opener = urllib.request.urlopen if follow_redirects else _NO_REDIRECT_OPENER.open
        with opener(req, timeout=timeout) as resp:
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
    now = iso(utc_now())
    group_key = f"alertname=HighLatency,service=market-query-svc,run={run_id}"
    summary = ALERT_TITLE_FRAGMENT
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
        "commonAnnotations": {"summary": summary, "description": "M2 验收脚本生成的模拟告警"},
        "externalURL": "http://alertmanager:9093",
        "alerts": [
            {
                "status": "firing",
                "labels": {**labels, "instance": "market-query-svc-7d9c:9102"},
                "annotations": {"summary": summary, "description": "M2 验收脚本生成的模拟告警"},
                "startsAt": now,
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus:9090/graph",
                "fingerprint": f"smoke-m2-{run_id}",
            }
        ],
    }


def wait_for(predicate, *, timeout: float, interval: float, description: str):
    """轮询直到 predicate() 返回真值；返回该值，超时抛 CheckFailure。"""
    deadline = time.monotonic() + timeout
    last_error = ""
    while True:
        try:
            value = predicate()
            if value:
                return value
        except CheckFailure as exc:
            last_error = str(exc)
        if time.monotonic() >= deadline:
            suffix = f"（最后一次错误：{last_error}）" if last_error else ""
            raise CheckFailure(f"等待超时（{timeout:.0f}s）：{description}{suffix}")
        time.sleep(interval)


def _fetch_notifications(cookie: str):
    _, _, items, _ = request("GET", "/api/v1/notifications?limit=100", cookie=cookie)
    check(isinstance(items, list), f"通知列表响应异常: {items}")
    return items


def _notifications_for(items, incident_id: int):
    return [item for item in items if item.get("incident_id") == incident_id]


def ensure_notifications(cookie: str, incident_id: int, expected_types: set, *, timeout: float = 40):
    def _ready():
        items = _notifications_for(_fetch_notifications(cookie), incident_id)
        found = {item.get("event_type") for item in items}
        if expected_types.issubset(found):
            return items
        return None

    items = wait_for(
        _ready,
        timeout=timeout,
        interval=2.0,
        description=f"事故 #{incident_id} 的通知 {sorted(expected_types)} 落入 notifications",
    )
    seen_keys = [item.get("event_key") for item in items]
    check(len(seen_keys) == len(set(seen_keys)), f"通知 event_key 出现重复: {seen_keys}")
    for item in items:
        check(item.get("channel") == "simulated-oncall", f"通知 channel 异常: {item}")
        check(
            str(item.get("message", "")).startswith("【模拟值班群】"),
            f"通知文案缺少【模拟值班群】前缀: {item}",
        )
    return items


def find_real_incident(cookie: str, started_at: datetime):
    _, _, incidents, _ = request("GET", "/api/v1/incidents?limit=50", cookie=cookie)
    for item in incidents:
        if parse_iso(item.get("created_at", "")) < started_at:
            continue
        if item.get("service") != "market-query-svc":
            continue
        if ALERT_TITLE_FRAGMENT not in str(item.get("title", "")):
            continue
        _, _, detail, _ = request("GET", f"/api/v1/incidents/{item['id']}", cookie=cookie)
        alerts = detail.get("alerts") or []
        # 真实链路告警的 labels 来自 Prometheus 规则（无 run 标签）；脚本造的数据带 run=...
        if any("run" not in (alert.get("labels_json") or {}) for alert in alerts):
            return detail
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="DutyFlow M2 end-to-end smoke test")
    parser.add_argument("--skip-alert", action="store_true", help="skip the real Prometheus/Alertmanager alert chain")
    parser.add_argument("--skip-queue-check", action="store_true", help="skip notifications polling (no RabbitMQ/notifier locally)")
    parser.add_argument("--alert-seconds", type=float, default=45.0, help="how long m2_trigger_latency.py injects latency")
    parser.add_argument("--alert-wait", type=float, default=90.0, help="max seconds to wait for the real alert")
    parser.add_argument("--resolve-wait", type=float, default=90.0, help="max seconds to wait for alert recovery")
    args = parser.parse_args(argv)

    run_id = utc_now().strftime("%Y%m%d%H%M%S")
    total_steps = 9 if args.skip_alert else 12
    step = 0

    def progress(message: str) -> None:
        nonlocal step
        step += 1
        print(f"[{step}/{total_steps}] {message}")

    print(f"DutyFlow M2 smoke test -> {BASE_URL} (run={run_id})")

    # 1. 健康检查（公开）
    _, _, health, _ = request("GET", "/healthz")
    check(health.get("status") == "ok", f"healthz 非 ok: {health}")
    _, _, ready, _ = request("GET", "/readyz")
    checks = ready.get("checks", {})
    check(ready.get("status") == "ok", f"readyz 非 ok: {ready}")
    check(checks.get("database") == "ok", f"数据库未就绪: {checks}")
    check(checks.get("dedupe") == "ok", f"去重存储未就绪: {checks}")
    progress(f"healthz/readyz ok (dedupe_backend={checks.get('dedupe_backend')})")

    # 2. 匿名拦截：M2 新接口同样要求登录
    request("GET", "/api/v1/notifications", expected=401)
    request("POST", "/api/v1/incidents/1/acknowledge", body={}, expected=401)
    request("POST", "/api/v1/incidents/1/resolve", body={}, expected=401)
    _, _, _, ack_form_headers = request(
        "POST",
        "/incidents/1/acknowledge",
        form={"note": "anonymous"},
        accept="text/html",
        follow_redirects=False,
        expected=303,
    )
    check(
        str(ack_form_headers.get("Location", "")).startswith("/login?next="),
        f"未登录表单处置应 303 跳登录，实际 {ack_form_headers.get('Location')!r}",
    )
    progress("anonymous gate ok (M2 APIs 401, form action 303 -> /login)")

    # 3. 登录
    admin_password = _resolve_admin_password()
    _, _, _, login_headers = request(
        "POST",
        "/login",
        form={"username": ADMIN_USERNAME, "password": admin_password, "next": "/"},
        accept="text/html",
        follow_redirects=False,
        expected=303,
    )
    check(login_headers.get("Location") == "/", "登录成功应 303 回到 /")
    cookie_pair = _session_cookie(login_headers)
    check(cookie_pair.startswith(f"{SESSION_COOKIE}="), "登录响应未下发会话 cookie")
    progress("login ok (session cookie issued)")

    # 4. 确定性事故：webhook 建单（带 run=run_id，用于和真实告警区分）
    payload = build_payload(run_id)
    _, _, created, _ = request("POST", "/api/v1/webhooks/alertmanager", body=payload, token=TOKEN)
    check(created.get("status") == "accepted", f"首次告警应 accepted，实际 {created}")
    check(created.get("duplicate") is False, f"首次告警不应 duplicate: {created}")
    api_incident_id = created.get("incident_id")
    api_incident_no = created.get("incident_no")
    check(isinstance(api_incident_id, int), f"缺少 incident_id: {created}")
    progress(f"webhook incident created -> {api_incident_no} (id={api_incident_id})")

    # 5. API 确认接手：操作者必须来自会话，忽略伪造的 X-Actor
    ack_body = {"note": "M2 验收：已接手排查"}
    _, _, ack_detail, _ = request(
        "POST",
        f"/api/v1/incidents/{api_incident_id}/acknowledge",
        body=ack_body,
        cookie=cookie_pair,
        headers={"X-Actor": "user:evil"},
    )
    check(ack_detail.get("status") == "acknowledged", f"确认接手后状态应为 acknowledged: {ack_detail.get('status')}")
    check(ack_detail.get("acknowledged_at"), "确认接手后缺少 acknowledged_at")
    ack_audit = (ack_detail.get("audit") or [])[-1]
    check(ack_audit.get("action") == "incident.acknowledged", f"审计末条应为 incident.acknowledged: {ack_audit.get('action')}")
    check(ack_audit.get("actor") == f"user:{ADMIN_USERNAME}", f"操作者应来自登录会话，实际 {ack_audit.get('actor')!r}")
    check(
        (ack_audit.get("payload_json") or {}).get("note") == ack_body["note"],
        "确认接手备注未写入审计",
    )
    _, _, conflict, _ = request(
        "POST", f"/api/v1/incidents/{api_incident_id}/acknowledge", body={}, cookie=cookie_pair, expected=409
    )
    check("already acknowledged" in str(conflict.get("detail", "")), f"重复确认应 409: {conflict}")
    progress("API acknowledge ok (actor=user:%s, duplicate -> 409)" % ADMIN_USERNAME)

    # 6. API 标记恢复：闭环并校验重复操作
    _, _, resolved_detail, _ = request(
        "POST",
        f"/api/v1/incidents/{api_incident_id}/resolve",
        body={"note": "M2 验收：延迟已恢复"},
        cookie=cookie_pair,
    )
    check(resolved_detail.get("status") == "resolved", f"标记恢复后状态应为 resolved: {resolved_detail.get('status')}")
    check(resolved_detail.get("resolved_at"), "标记恢复后缺少 resolved_at")
    _, _, conflict2, _ = request(
        "POST", f"/api/v1/incidents/{api_incident_id}/resolve", body={}, cookie=cookie_pair, expected=409
    )
    check("already resolved" in str(conflict2.get("detail", "")), f"重复恢复应 409: {conflict2}")
    _, detail_page, _, _ = request(
        "GET", f"/incidents/{api_incident_id}", accept="text/html", cookie=cookie_pair
    )
    check("事故已闭环" in detail_page, "详情页闭环状态未渲染")
    progress(f"API resolve ok -> resolved (id={api_incident_id}); duplicate -> 409; closed page ok")

    if args.skip_queue_check:
        progress("notifications check skipped (--skip-queue-check)")
    else:
        # 7. 通知链路：created / acknowledged / resolved 三条事件由 notifier 幂等落库
        items = ensure_notifications(
            cookie_pair,
            api_incident_id,
            {"incident.created", "incident.acknowledged", "incident.resolved"},
        )
        types = [item["event_type"] for item in items]
        progress(f"notifications ok for #{api_incident_id} (types={types})")

    # 8. 审计链校验（至少包含：登录 + 建档 + 确认接手 + 标记恢复）
    _, _, verify, _ = request("GET", "/api/v1/audit/verify", cookie=cookie_pair)
    check(verify.get("valid") is True, f"审计链校验失败: {verify}")
    check(verify.get("entries", 0) >= 4, f"审计链条目过少: {verify}")
    progress(f"audit chain valid (entries={verify.get('entries')})")

    if not args.skip_alert:
        trigger_script = ROOT / "scripts" / "m2_trigger_latency.py"
        check(trigger_script.exists(), f"缺少触发脚本: {trigger_script}")
        alert_started = utc_now()
        print(f"    -> 运行 m2_trigger_latency.py --seconds {args.alert_seconds:g}（注入 900ms 延迟）...")
        proc = subprocess.Popen(
            [sys.executable, str(trigger_script), "--seconds", f"{args.alert_seconds:g}"],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        t0 = time.monotonic()
        try:
            real = wait_for(
                lambda: find_real_incident(cookie_pair, alert_started),
                timeout=args.alert_wait,
                interval=3.0,
                description="Prometheus HighLatency -> Alertmanager -> webhook 自动建单",
            )
            elapsed = time.monotonic() - t0
            real_id = real["id"]
            real_no = real["incident_no"]
            alerts = real.get("alerts") or []
            check(alerts, f"真实告警事故缺少 alert: {real_id}")
            alert = alerts[0]
            check(alert.get("alertname") == "HighLatency", f"真实告警 alertname 异常: {alert.get('alertname')}")
            check(alert.get("severity") == "critical", f"真实告警 severity 应为 critical: {alert.get('severity')}")
            check(alert.get("status") == "firing", f"真实告警状态应 firing: {alert.get('status')}")
            labels = alert.get("labels_json") or {}
            check(labels.get("service") == "market-query-svc", f"真实告警 labels 缺少 service: {labels}")
            check(labels.get("team") == "dutyflow", f"真实告警 labels 缺少 team=dutyflow: {labels}")
            check(real.get("status") == "open", f"真实告警建档后事故应为 open: {real.get('status')}")
            progress(f"real alert chain ok -> {real_no} (id={real_id}) in {elapsed:.1f}s")

            # 9. 浏览器表单处置：确认接手 -> 标记恢复
            _, _, _, ack_headers = request(
                "POST",
                f"/incidents/{real_id}/acknowledge",
                form={"note": "M2 验收：值班员已接手"},
                accept="text/html",
                cookie=cookie_pair,
                follow_redirects=False,
                expected=303,
            )
            check(
                ack_headers.get("Location") == f"/incidents/{real_id}?notice=acked",
                f"表单确认接手应 303 到 notice=acked，实际 {ack_headers.get('Location')!r}",
            )
            _, acked_page, _, _ = request(
                "GET", f"/incidents/{real_id}?notice=acked", accept="text/html", cookie=cookie_pair
            )
            check("已确认接手" in acked_page, "详情页缺少确认接手提示")
            check(real_no in acked_page, "详情页缺少真实事故编号")
            _, _, _, resolve_headers = request(
                "POST",
                f"/incidents/{real_id}/resolve",
                form={"note": "M2 验收：告警已恢复"},
                accept="text/html",
                cookie=cookie_pair,
                follow_redirects=False,
                expected=303,
            )
            check(
                resolve_headers.get("Location") == f"/incidents/{real_id}?notice=resolved",
                f"表单标记恢复应 303 到 notice=resolved，实际 {resolve_headers.get('Location')!r}",
            )
            _, closed_page, _, _ = request(
                "GET", f"/incidents/{real_id}?notice=resolved", accept="text/html", cookie=cookie_pair
            )
            check("已标记恢复" in closed_page, "详情页缺少标记恢复提示")
            check("事故已闭环" in closed_page, "详情页缺少事故闭环状态")
            progress(f"form actions ok on real incident -> acknowledged -> resolved (id={real_id})")
        finally:
            try:
                out, _ = proc.communicate(timeout=args.alert_seconds + 60)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, _ = proc.communicate()
            if out:
                print("    --- m2_trigger_latency.py output ---")
                for line in out.strip().splitlines():
                    print("    " + line)

        # 10. 等待延迟复位后的告警恢复（alert_resolved），事故保持已闭环
        def _alert_resolved():
            _, _, detail, _ = request("GET", f"/api/v1/incidents/{real_id}", cookie=cookie_pair)
            alerts = detail.get("alerts") or []
            events = [event.get("event_type") for event in (detail.get("events") or [])]
            if alerts and alerts[0].get("status") == "resolved" and "alert_resolved" in events:
                return detail
            return None

        recovered = wait_for(
            _alert_resolved,
            timeout=args.resolve_wait,
            interval=3.0,
            description="延迟停止后 Prometheus 告警恢复并写入 alert_resolved",
        )
        check(recovered.get("status") == "resolved", f"告警恢复后事故应保持 resolved: {recovered.get('status')}")
        audit_actions = [row.get("action") for row in (recovered.get("audit") or [])]
        check("alert.resolved" in audit_actions, f"审计链缺少 alert.resolved: {audit_actions}")
        _, recovered_page, _, _ = request(
            "GET", f"/incidents/{real_id}", accept="text/html", cookie=cookie_pair
        )
        check("告警已恢复" in recovered_page, "详情页缺少告警恢复事件")
        _, _, verify_after, _ = request("GET", "/api/v1/audit/verify", cookie=cookie_pair)
        check(verify_after.get("valid") is True, f"告警恢复后审计链校验失败: {verify_after}")
        check(verify_after.get("entries", 0) >= 8, f"真实告警链路后审计链条目过少: {verify_after}")
        progress(
            f"alert recovery ok (alert_resolved; incident stays resolved; audit entries={verify_after.get('entries')})"
        )

        if not args.skip_queue_check:
            # 11b 合并到步骤 10 之后：真实事故的三条事件通知
            real_items = ensure_notifications(
                cookie_pair,
                real_id,
                {"incident.created", "incident.acknowledged", "incident.resolved"},
            )
            print(f"    -> real incident notifications: {[item['event_type'] for item in real_items]}")
        else:
            print("    -> notifications check skipped for real incident (--skip-queue-check)")

    # 最后：登出后旧 cookie 不可重放
    _, _, _, logout_headers = request(
        "GET", "/logout", accept="text/html", cookie=cookie_pair, follow_redirects=False, expected=303
    )
    check(logout_headers.get("Location") == "/login", "登出应 303 到 /login")
    _, _, _, replay_headers = request(
        "GET", "/", accept="text/html", cookie=cookie_pair, follow_redirects=False, expected=303
    )
    check(replay_headers.get("Location") == "/login", "登出后旧 cookie 仍可打开控制台")
    request("GET", "/api/v1/notifications", cookie=cookie_pair, expected=401)
    progress("logout revoked session; old cookie replay blocked")

    print("M2 SMOKE PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CheckFailure as exc:
        print(f"M2 SMOKE FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
