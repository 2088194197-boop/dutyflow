#!/usr/bin/env python3
"""DutyFlow M3 端到端验收脚本（仅标准库，可在云主机或本机运行）。

覆盖内容（14 步）：
- 匿名访问 M3 页面/接口被拦截；
- 管理员登录后预案库、审批队列、冻结窗口；
- 人工冻结覆盖 force_open -> 生成 dry-run 计划 -> 提交四眼审批 -> 两名审批人通过 ->
  发起执行请求（仅记录，M4 才真正执行）；
- 角色边界：值班员不能审批、审批人不能生成计划、非管理员不能改冻结窗口；
- 管理员发起计划后自审被拒（四眼原则），随后由审批人驳回清理队列；
- force_frozen 下直接提交被拒 -> 填写 break-glass 理由提交 -> 审批人驳回 -> 执行被拒；
- 事故时间线与审计链覆盖计划/审批/执行/驳回；审计链校验通过；
- 清除冻结覆盖后恢复自动判断；登出后旧 Cookie 重放被拦截。

用法（在项目根目录，云主机 /opt/dutyflow）：
  bash scripts/m3_prepare.sh                 # 见下方说明：迁移 + 生成演示账号（只需一次）
  python3 scripts/smoke_m3.py                # 交互式输入管理员密码
  DUTYFLOW_ADMIN_PASSWORD=xxx python3 scripts/smoke_m3.py
  BASE_URL=http://127.0.0.1:8000 python3 scripts/smoke_m3.py --demo-users .preview/demo_users_test.txt

前置条件：
- 已执行数据库迁移（users / runbook_runs / runbook_approvals / freeze_overrides）；
- 已用 `python3 scripts/seed_users.py --demo` 生成演示账号（oncall / approver1 / approver2），
  默认从 deploy/demo_users.txt 读取（可用 --demo-users 指定路径）；
- 管理员账号为 .env 中的 ADMIN_USERNAME，密码在运行时输入（不落盘）。

注意：脚本会设置并最终清除“今天（CST）”的人工冻结覆盖；如当天本来有人工覆盖，会被清除后回到自动判断。
"""
from __future__ import annotations

import argparse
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
ALERT_TITLE = "行情查询接口 P99 延迟超过 800ms"


def _load_env_file() -> dict:
    values = {}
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
DEMO_USERS_ENV = os.getenv("DUTYFLOW_DEMO_USERS") or ""


class CheckFailure(RuntimeError):
    pass


def check(condition, message):
    if not condition:
        raise CheckFailure(message)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def request(method, path, *, body=None, form=None, token=None, cookie=None, headers=None,
            expected=200, follow_redirects=True, accept="application/json", timeout=20):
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
        req_headers["Authorization"] = "Bearer " + token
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
        raise CheckFailure("无法连接 %s%s: %s" % (BASE_URL, path, exc.reason)) from exc
    text = raw.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text) if text else {}
    except json.JSONDecodeError:
        payload = {}
    expected_codes = (expected,) if isinstance(expected, int) else expected
    if status not in expected_codes:
        raise CheckFailure("%s %s 期望 HTTP %s，实际 %s: %s" % (method, path, expected_codes, status, text[:300]))
    return status, text, payload, resp_headers


def _session_cookie(headers) -> str:
    raw = headers.get("Set-Cookie", "") if headers is not None else ""
    if not raw:
        return ""
    return raw.split(";", 1)[0].strip()


def _redirect_path(headers) -> str:
    raw = headers.get("Location", "") if headers is not None else ""
    parsed = urllib.parse.urlparse(raw)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    return path


def _read_demo_users(path: Path) -> dict:
    users = {}
    if not path.exists():
        raise CheckFailure(
            "未找到演示账号文件 %s；请先在项目根目录执行：python3 scripts/seed_users.py --demo" % path
        )
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        if name and value.strip():
            users[name] = value.strip()
    return users


def _resolve_admin_password() -> str:
    if ADMIN_PASSWORD_ENV:
        return ADMIN_PASSWORD_ENV
    try:
        password = getpass.getpass("输入 DutyFlow 管理员 %s 的密码（不回显）: " % ADMIN_USERNAME)
    except (EOFError, KeyboardInterrupt):
        raise CheckFailure("未获取到登录密码：请在终端交互式运行，或设置 DUTYFLOW_ADMIN_PASSWORD") from None
    if not password:
        raise CheckFailure("登录密码为空；请在终端交互式运行，或设置 DUTYFLOW_ADMIN_PASSWORD")
    return password


def login(username: str, password: str) -> str:
    _, _, _, headers = request(
        "POST", "/login", form={"username": username, "password": password, "next": "/"},
        expected=303, follow_redirects=False, accept="text/html",
    )
    check(_redirect_path(headers) == "/", "登录 %s 后未跳转到 /：%s" % (username, _redirect_path(headers)))
    cookie = _session_cookie(headers)
    check(cookie.startswith(SESSION_COOKIE + "="), "登录 %s 未返回会话 Cookie" % username)
    check("HttpOnly" in (headers.get("Set-Cookie", "") or ""), "会话 Cookie 缺少 HttpOnly")
    return cookie


def alert_payload(run_id: str) -> dict:
    now = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    labels = {
        "alertname": "HighLatency",
        "service": "market-query-svc",
        "severity": "critical",
        "env": "demo",
        "run": run_id,
    }
    return {
        "version": "4",
        "groupKey": "alertname=HighLatency,service=market-query-svc,run=%s" % run_id,
        "status": "firing",
        "receiver": "dutyflow",
        "groupLabels": {"alertname": "HighLatency", "service": "market-query-svc"},
        "commonLabels": labels,
        "commonAnnotations": {"summary": ALERT_TITLE, "description": "M3 验收脚本生成的模拟告警"},
        "externalURL": "http://alertmanager:9093",
        "alerts": [{
            "status": "firing",
            "labels": dict(labels, instance="market-query-svc-7d9c:9102"),
            "annotations": {"summary": ALERT_TITLE, "description": "M3 验收脚本生成的模拟告警"},
            "startsAt": now,
            "endsAt": "0001-01-01T00:00:00Z",
            "generatorURL": "http://prometheus:9090/graph",
            "fingerprint": "m3smoke-%s" % run_id,
        }],
    }


def create_incident(run_id: str) -> dict:
    _, _, payload, _ = request(
        "POST", "/api/v1/webhooks/alertmanager", body=alert_payload(run_id), token=TOKEN,
        expected=200, accept="application/json",
    )
    check(payload.get("status") == "accepted" and payload.get("duplicate") is False,
          "webhook 未创建新事故：%s" % payload)
    return payload


def run_payload(cookie: str, run_id: int) -> dict:
    _, _, payload, _ = request("GET", "/api/v1/runbook-runs/%d" % run_id, cookie=cookie)
    return payload


def incident_payload(cookie: str, incident_id: int) -> dict:
    _, _, payload, _ = request("GET", "/api/v1/incidents/%d" % incident_id, cookie=cookie)
    return payload


def main(argv=None) -> int:
    global BASE_URL
    parser = argparse.ArgumentParser(description="DutyFlow M3 end-to-end smoke test")
    parser.add_argument(
        "--demo-users",
        default=DEMO_USERS_ENV or str(ROOT / "deploy" / "demo_users.txt"),
        help="固定演示凭据文件（默认 deploy/demo_users.txt；由 seed_users.py --demo 生成/复用，--rotate 才轮换）",
    )
    parser.add_argument("--base-url", default=BASE_URL, help="控制台地址，默认 %s" % BASE_URL)
    args = parser.parse_args(argv)
    BASE_URL = args.base_url.rstrip("/")
    total_steps = 14
    step = 0

    def start(title: str) -> None:
        nonlocal step
        step += 1
        print("[%d/%d] %s" % (step, total_steps, title), flush=True)

    run_stamp = utc_now().strftime("%Y%m%d%H%M%S")
    demo_users = _read_demo_users(Path(args.demo_users))
    for name in ("oncall", "approver1", "approver2"):
        check(name in demo_users, "演示账号文件缺少 %s；请重新执行 python3 scripts/seed_users.py --demo" % name)
    admin_password = _resolve_admin_password()

    print("DutyFlow M3 smoke test -> %s (run=%s)" % (BASE_URL, run_stamp), flush=True)

    # 1. health
    start("healthz/readyz")
    _, _, health, _ = request("GET", "/healthz")
    check(health.get("status") == "ok", "healthz 异常：%s" % health)
    _, _, ready, _ = request("GET", "/readyz")
    checks = ready.get("checks") or {}
    check(ready.get("status") == "ok" and checks.get("database") == "ok" and checks.get("dedupe") == "ok",
          "readyz 异常：%s" % ready)
    print("    readyz ok (dedupe_backend=%s)" % checks.get("dedupe_backend"))

    # 2. anonymous gate
    start("anonymous gate")
    for path in ("/runbooks", "/approvals", "/runbook-runs/1"):
        _, _, _, headers = request("GET", path, accept="text/html", follow_redirects=False, expected=303)
        location = _redirect_path(headers)
        check(location.startswith("/login?next="), "匿名访问 %s 未跳转登录页：%s" % (path, location))
    for path in ("/api/v1/runbooks", "/api/v1/runbook-runs", "/api/v1/runbook-runs/1", "/api/v1/config/change-window"):
        _, _, payload, _ = request("GET", path, expected=401)
        check(payload.get("detail") == "authentication required", "%s 未返回 401 JSON" % path)
    _, _, _, headers = request(
        "POST", "/incidents/1/runbooks/rollback-market-query/plan", form={"x": "1"},
        accept="text/html", follow_redirects=False, expected=303,
    )
    check(_redirect_path(headers).startswith("/login?next="), "匿名提交计划未被拦截")
    _, _, payload, _ = request("POST", "/api/v1/runbook-runs/1/approve", body={}, expected=401)
    check(payload.get("detail") == "authentication required", "匿名审批未返回 401")
    request("PUT", "/api/v1/config/change-window/override", body={"mode": "force_open"}, expected=401)
    print("    anonymous gate ok (pages 303 -> /login, APIs 401, forms 303 -> /login)")

    # 3. admin login + library + queue + window
    start("admin login + runbook library + approvals page")
    admin_cookie = login(ADMIN_USERNAME, admin_password)
    _, page, _, _ = request("GET", "/runbooks", cookie=admin_cookie, accept="text/html")
    for text in ("处置预案库", "回滚行情查询服务到上一版本", "只读排查行情查询服务", "open-maintenance-page"):
        check(text in page, "/runbooks 页面缺少：%s" % text)
    _, queue_page, _, _ = request("GET", "/approvals", cookie=admin_cookie, accept="text/html")
    for text in ("审批队列", "变更冻结窗口", "写入冻结覆盖", "等待审批"):
        check(text in queue_page, "/approvals 页面缺少：%s" % text)
    _, _, library, _ = request("GET", "/api/v1/runbooks", cookie=admin_cookie)
    names = sorted(item["name"] for item in library.get("runbooks") or [])
    check(names == ["inspect-market-query", "open-maintenance-page", "rollback-market-query"],
          "预案库内容不符合预期：%s" % names)
    check(library.get("approval_quorum") == 2 and library.get("approval_ttl_seconds") == 1800,
          "审批 quorum/TTL 不符合预期：%s" % library)
    _, _, window, _ = request("GET", "/api/v1/config/change-window", cookie=admin_cookie)
    today = window.get("effective_date")
    check(bool(today), "未取得今日 CST 日期：%s" % window)
    print("    admin login ok; runbooks=3 quorum=2 ttl=30m; today=%s auto_window=%s frozen=%s"
          % (today, window.get("label"), window.get("frozen")))

    # 4. admin override -> force_open
    start("admin sets change-window override force_open")
    _, _, saved, _ = request(
        "PUT", "/api/v1/config/change-window/override", cookie=admin_cookie,
        body={"effective_date": today, "mode": "force_open", "note": "M3 smoke %s 放行" % run_stamp},
    )
    check(saved.get("override", {}).get("mode") == "force_open", "force_open 覆盖未生效：%s" % saved)
    cw = saved.get("change_window") or {}
    check(cw.get("frozen") is False and cw.get("reason_code") == "override_open",
          "force_open 后窗口状态异常：%s" % cw)
    print("    override saved: frozen=%s reason=%s" % (cw.get("frozen"), cw.get("reason_code")))

    # 5. incident A
    start("create incident A via webhook")
    incident_a = create_incident("m3smoke-%s-a" % run_stamp)
    incident_a_id = int(incident_a["incident_id"])
    print("    incident A -> %s (id=%d)" % (incident_a.get("incident_no"), incident_a_id))

    # 6. requester plans via form (dry-run)
    start("requester generates dry-run plan (form)")
    oncall_cookie = login("oncall", demo_users["oncall"])
    _, incident_page, _, _ = request("GET", "/incidents/%d" % incident_a_id, cookie=oncall_cookie, accept="text/html")
    for text in ("可执行预案", "回滚行情查询服务到上一版本", "生成处置计划", "四眼审批"):
        check(text in incident_page, "事故页缺少：%s" % text)
    check(('/incidents/%d/runbooks/rollback-market-query/plan' % incident_a_id) in incident_page,
          "事故页缺少回滚预案的计划表单")
    _, _, _, headers = request(
        "POST", "/incidents/%d/runbooks/rollback-market-query/plan" % incident_a_id,
        cookie=oncall_cookie, form={"x": "1"}, accept="text/html", follow_redirects=False, expected=303,
    )
    location = _redirect_path(headers)
    check(location.startswith("/runbook-runs/") and "notice=plan_created" in location,
          "生成计划后跳转异常：%s" % location)
    run_id = int(location.split("/runbook-runs/", 1)[1].split("?", 1)[0])
    _, run_page, _, _ = request("GET", "/runbook-runs/%d" % run_id, cookie=oncall_cookie, accept="text/html")
    for text in ("提交四眼审批", "回滚行情查询服务到上一版本", "dry-run", "爆炸半径"):
        check(text in run_page, "计划页缺少：%s" % text)
    run = run_payload(oncall_cookie, run_id)
    check(run.get("status") == "planned" and run.get("destructive") is True, "计划初始状态异常：%s" % run.get("status"))
    steps = (run.get("plan") or {}).get("steps") or []
    check([item["id"] for item in steps] == ["s1", "s2", "s3"], "dry-run 步骤异常：%s" % steps)
    check(steps[1]["action"] == "k8s.rollout_undo" and steps[1]["dry_run"]["would_change"] is True,
          "dry-run 回滚步骤异常：%s" % steps[1])
    check(len(run.get("snapshot_sha256") or "") == 64, "计划快照 sha256 缺失")
    print("    plan OK -> %s (id=%d, %d steps, dry-run)" % (run.get("run_no"), run_id, len(steps)))

    # 7. requester submits for approval; cannot self-approve
    start("requester submits four-eyes approval")
    _, _, _, headers = request(
        "POST", "/runbook-runs/%d/request-approval" % run_id, cookie=oncall_cookie,
        form={"note": "P99 持续超过 800ms，按预案回滚"}, accept="text/html", follow_redirects=False, expected=303,
    )
    location = _redirect_path(headers)
    check("notice=approval_requested" in location, "提交审批后 notice 异常：%s" % location)
    _, pending_page, _, _ = request("GET", location, cookie=oncall_cookie, accept="text/html")
    for text in ("等待审批人投票", "四眼原则：发起人不能自审"):
        check(text in pending_page, "待审批页缺少：%s" % text)
    run = run_payload(oncall_cookie, run_id)
    check(run.get("status") == "pending_approval" and run.get("requested_by") == "user:oncall",
          "待审批状态异常：%s" % run.get("status"))
    check(run.get("approval_expires_at") is not None and run.get("break_glass") is False,
          "审批窗口/break-glass 字段异常")
    _, _, denied, _ = request("POST", "/api/v1/runbook-runs/%d/approve" % run_id, cookie=oncall_cookie, body={}, expected=403)
    check(str(denied.get("detail", "")).startswith("forbidden_role:"), "值班员审批未返回 forbidden_role：%s" % denied)
    print("    pending_approval ok; requester approve blocked (403 forbidden_role)")

    # 8. four-eyes: two approvers
    start("four-eyes: approver1 + approver2 reach quorum")
    approver1_cookie = login("approver1", demo_users["approver1"])
    approver2_cookie = login("approver2", demo_users["approver2"])
    _, approver_queue, _, _ = request("GET", "/approvals", cookie=approver1_cookie, accept="text/html")
    check("进入审批" in approver_queue, "审批人队列页缺少「进入审批」")
    _, _, _, headers = request(
        "POST", "/runbook-runs/%d/approve" % run_id, cookie=approver1_cookie,
        form={"note": "已核对爆炸半径，同意回滚"}, accept="text/html", follow_redirects=False, expected=303,
    )
    location = _redirect_path(headers)
    check("notice=approval_recorded" in location, "第一票后 notice 异常：%s" % location)
    _, voted_page, _, _ = request("GET", location, cookie=approver1_cookie, accept="text/html")
    check("你已完成投票" in voted_page, "第一票后页面未显示已投票")
    check(('/runbook-runs/%d/approve' % run_id) not in voted_page, "第一票后仍显示审批表单")
    _, _, dup, _ = request("POST", "/api/v1/runbook-runs/%d/approve" % run_id, cookie=approver1_cookie, body={}, expected=409)
    check(str(dup.get("detail", "")).startswith("duplicate_approval:"), "重复审批未返回 duplicate_approval：%s" % dup)
    _, _, mid, _ = request("GET", "/api/v1/runbook-runs/%d" % run_id, cookie=approver1_cookie)
    check(mid.get("status") == "pending_approval" and mid.get("approved_count") == 1, "第一票后状态异常")
    _, _, _, headers = request(
        "POST", "/runbook-runs/%d/approve" % run_id, cookie=approver2_cookie,
        form={"note": "第二票同意回滚"}, accept="text/html", follow_redirects=False, expected=303,
    )
    location = _redirect_path(headers)
    check("notice=runbook_approved" in location, "第二票后 notice 异常：%s" % location)
    _, approved_page, _, _ = request("GET", location, cookie=approver2_cookie, accept="text/html")
    for text in ("四眼审批通过", "审批已通过，发起执行请求", "当前角色无执行请求权限"):
        check(text in approved_page, "通过页缺少：%s" % text)
    check(('/runbook-runs/%d/execute' % run_id) not in approved_page, "审批人页面不应出现执行表单")
    run = run_payload(oncall_cookie, run_id)
    check(run.get("status") == "approved" and run.get("approved_count") == 2 and run.get("pending_approvals") == 0,
          "审批通过后状态异常：%s" % run)
    check(run.get("approved_at") is not None and run.get("execution_expires_at") is not None,
          "审批通过后缺少 approved_at/execution_expires_at")
    print("    four-eyes OK: approver1 1/2 -> approver2 2/2 approved; duplicate -> 409")

    # 9. role guards
    start("role boundaries (approver cannot plan, requester cannot override)")
    _, _, denied, _ = request(
        "POST", "/api/v1/incidents/%d/runbooks/rollback-market-query/plan" % incident_a_id,
        cookie=approver1_cookie, expected=403,
    )
    check(str(denied.get("detail", "")).startswith("forbidden_role:"), "审批人计划未返回 forbidden_role：%s" % denied)
    _, _, denied, _ = request(
        "PUT", "/api/v1/config/change-window/override", cookie=oncall_cookie,
        body={"effective_date": today, "mode": "force_frozen"}, expected=403,
    )
    check(str(denied.get("detail", "")).startswith("forbidden_role:"), "值班员修改冻结窗口未返回 forbidden_role：%s" % denied)
    _, _, _, headers = request(
        "POST", "/runbooks/change-window/override", cookie=oncall_cookie,
        form={"effective_date": today, "mode": "force_frozen"}, accept="text/html", follow_redirects=False, expected=303,
    )
    check("notice=forbidden_role" in _redirect_path(headers), "值班员提交覆盖表单未返回 forbidden_role")
    print("    role guards ok (approver plan 403, requester override 403 / notice=forbidden_role)")

    # 10. admin self-approval forbidden; approver1 rejects to clean queue
    start("admin self-approval forbidden, then approver rejects")
    _, _, planned, _ = request(
        "POST", "/api/v1/incidents/%d/runbooks/inspect-market-query/plan" % incident_a_id,
        cookie=admin_cookie, expected=201,
    )
    self_run_id = int(planned["id"])
    _, _, requested, _ = request(
        "POST", "/api/v1/runbook-runs/%d/request-approval" % self_run_id, cookie=admin_cookie,
        body={"note": "管理员发起，用于验证自审拦截"},
    )
    check(requested.get("status") == "pending_approval", "管理员计划未进入待审批")
    _, _, self_vote, _ = request(
        "POST", "/api/v1/runbook-runs/%d/approve" % self_run_id, cookie=admin_cookie,
        body={"note": "self"}, expected=403,
    )
    check(str(self_vote.get("detail", "")).startswith("self_approval_forbidden:"),
          "管理员自审未返回 self_approval_forbidden：%s" % self_vote)
    _, _, _, headers = request(
        "POST", "/runbook-runs/%d/reject" % self_run_id, cookie=approver1_cookie,
        form={"note": "管理员自审演示计划，予以驳回"}, accept="text/html", follow_redirects=False, expected=303,
    )
    location = _redirect_path(headers)
    check("notice=runbook_rejected" in location, "驳回后 notice 异常：%s" % location)
    _, rejected_page, _, _ = request("GET", location, cookie=approver1_cookie, accept="text/html")
    for text in ("审批驳回", "管理员自审演示计划，予以驳回"):
        check(text in rejected_page, "驳回页缺少：%s" % text)
    self_run = run_payload(approver1_cookie, self_run_id)
    check(self_run.get("status") == "rejected" and self_run.get("rejected_by") == "user:approver1",
          "驳回后状态异常：%s" % self_run.get("status"))
    print("    self-approval blocked (403 self_approval_forbidden); admin run rejected by approver1")

    # 11. requester requests execution (recorded only; M4 executes)
    start("requester requests execution (M4 executor deferred)")
    _, _, _, headers = request(
        "POST", "/runbook-runs/%d/execute" % run_id, cookie=oncall_cookie,
        form={"note": "按审批计划请求执行"}, accept="text/html", follow_redirects=False, expected=303,
    )
    location = _redirect_path(headers)
    check("notice=execution_requested" in location, "执行请求 notice 异常：%s" % location)
    _, done_page, _, _ = request("GET", location, cookie=oncall_cookie, accept="text/html")
    for text in ("执行请求已记录", "等待 M4 执行器"):
        check(text in done_page, "执行请求页缺少：%s" % text)
    run = run_payload(oncall_cookie, run_id)
    check(run.get("status") == "execution_requested" and run.get("execution_requested_by") == "user:oncall",
          "执行请求后状态异常：%s" % run.get("status"))
    _, _, dup_exec, _ = request(
        "POST", "/api/v1/runbook-runs/%d/execute" % run_id, cookie=oncall_cookie, body={}, expected=409,
    )
    check(str(dup_exec.get("detail", "")).startswith("approval_required:"),
          "重复执行请求未返回 approval_required：%s" % dup_exec)
    print("    execution_requested ok; duplicate execute -> 409 approval_required")

    # 12. frozen window: break-glass required; approver rejects; execute refused
    start("frozen window: break-glass required, reject, execute guarded")
    _, _, frozen_saved, _ = request(
        "PUT", "/api/v1/config/change-window/override", cookie=admin_cookie,
        body={"effective_date": today, "mode": "force_frozen", "note": "M3 smoke %s 冻结" % run_stamp},
    )
    cw = frozen_saved.get("change_window") or {}
    check(cw.get("frozen") is True and cw.get("reason_code") == "override_frozen",
          "force_frozen 后窗口状态异常：%s" % cw)
    incident_b = create_incident("m3smoke-%s-b" % run_stamp)
    incident_b_id = int(incident_b["incident_id"])
    _, _, _, headers = request(
        "POST", "/incidents/%d/runbooks/rollback-market-query/plan" % incident_b_id,
        cookie=oncall_cookie, form={"x": "1"}, accept="text/html", follow_redirects=False, expected=303,
    )
    location = _redirect_path(headers)
    check(location.startswith("/runbook-runs/"), "冻结窗口下生成计划异常：%s" % location)
    run2_id = int(location.split("/runbook-runs/", 1)[1].split("?", 1)[0])
    _, _, _, headers = request(
        "POST", "/runbook-runs/%d/request-approval" % run2_id, cookie=oncall_cookie,
        form={"note": "冻结期直接提交"}, accept="text/html", follow_redirects=False, expected=303,
    )
    location = _redirect_path(headers)
    check("notice=break_glass_reason_required" in location, "冻结期直接提交 notice 异常：%s" % location)
    _, err_page, _, _ = request("GET", location, cookie=oncall_cookie, accept="text/html")
    check("缺少 break-glass 理由" in err_page, "缺少 break-glass 理由提示")
    run2 = run_payload(oncall_cookie, run2_id)
    check(run2.get("status") == "planned", "缺少理由时计划状态不应变化：%s" % run2.get("status"))
    break_reason = "行情延迟持续扩大，已获值班负责人授权"
    _, _, _, headers = request(
        "POST", "/runbook-runs/%d/request-approval" % run2_id, cookie=oncall_cookie,
        form={"note": "行情延迟扩大", "break_glass_reason": break_reason},
        accept="text/html", follow_redirects=False, expected=303,
    )
    location = _redirect_path(headers)
    check("notice=break_glass" in location, "break-glass 提交 notice 异常：%s" % location)
    _, bg_page, _, _ = request("GET", location, cookie=oncall_cookie, accept="text/html")
    for text in ("BREAK-GLASS 放行申请", break_reason):
        check(text in bg_page, "break-glass 页面缺少：%s" % text)
    run2 = run_payload(oncall_cookie, run2_id)
    check(run2.get("status") == "pending_approval" and run2.get("break_glass") is True,
          "break-glass 提交后状态异常：%s" % run2.get("status"))
    _, _, _, headers = request(
        "POST", "/runbook-runs/%d/reject" % run2_id, cookie=approver1_cookie,
        form={"note": "影响范围超出当前事故等级，改为只读排查"}, accept="text/html", follow_redirects=False, expected=303,
    )
    location = _redirect_path(headers)
    check("notice=runbook_rejected" in location, "驳回 notice 异常：%s" % location)
    _, _, exec_denied, _ = request("POST", "/api/v1/runbook-runs/%d/execute" % run2_id, cookie=oncall_cookie, body={}, expected=409)
    check(str(exec_denied.get("detail", "")).startswith("approval_required:"),
          "被驳回计划执行未返回 approval_required：%s" % exec_denied)
    print("    break-glass required -> submitted -> rejected; execute -> 409 approval_required")

    # 13. audit chain + incident timelines
    start("audit chain and incident timelines")
    detail_a = incident_payload(oncall_cookie, incident_a_id)
    actions_a = [row["action"] for row in detail_a.get("audit") or []]
    for action in ("incident.created", "runbook.planned", "approval.requested", "approval.approved",
                   "runbook.execution_requested"):
        check(action in actions_a, "事故 A 审计链缺少 %s：%s" % (action, actions_a))
    check(actions_a.count("approval.approved") == 2, "事故 A 应有两票通过审计：%s" % actions_a)
    events_a = [row["event_type"] for row in detail_a.get("events") or []]
    for event_type in ("incident_created", "alert_received", "runbook_planned", "runbook_approval_requested",
                       "runbook_approval_recorded", "runbook_approved", "runbook_execution_requested"):
        check(event_type in events_a, "事故 A 时间线缺少 %s：%s" % (event_type, events_a))
    detail_b = incident_payload(oncall_cookie, incident_b_id)
    actions_b = [row["action"] for row in detail_b.get("audit") or []]
    for action in ("incident.created", "runbook.planned", "approval.requested", "approval.rejected"):
        check(action in actions_b, "事故 B 审计链缺少 %s：%s" % (action, actions_b))
    check("runbook.execution_requested" not in actions_b, "被驳回事故不应出现执行请求审计")
    events_b = [row["event_type"] for row in detail_b.get("events") or []]
    check("runbook_rejected" in events_b, "事故 B 时间线缺少 runbook_rejected：%s" % events_b)
    _, _, verify, _ = request("GET", "/api/v1/audit/verify", cookie=oncall_cookie)
    check(verify.get("valid") is True and verify.get("entries", 0) >= 12, "审计链校验失败：%s" % verify)
    print("    audit chain valid (entries=%d); incident A audit=%s" % (verify.get("entries"), actions_a))

    # 14. clear override, logout, old cookie replay blocked
    start("clear override, logout, old cookie replay blocked")
    _, _, _, headers = request(
        "POST", "/runbooks/change-window/clear", cookie=admin_cookie,
        form={"effective_date": today}, accept="text/html", follow_redirects=False, expected=303,
    )
    location = _redirect_path(headers)
    check("notice=override_cleared" in location, "清除覆盖 notice 异常：%s" % location)
    _, cleared_page, _, _ = request("GET", location, cookie=admin_cookie, accept="text/html")
    check("冻结覆盖已清除" in cleared_page, "清除覆盖后页面缺少确认提示")
    _, _, cw_after, _ = request("GET", "/api/v1/config/change-window", cookie=admin_cookie)
    check(cw_after.get("override_mode") is None, "清除覆盖后 override_mode 应为空：%s" % cw_after.get("override_mode"))
    _, _, _, headers = request("GET", "/logout", cookie=admin_cookie, accept="text/html", follow_redirects=False, expected=303)
    check(_redirect_path(headers) == "/login", "登出后未跳转登录页")
    _, _, _, headers = request("GET", "/approvals", cookie=admin_cookie, accept="text/html", follow_redirects=False, expected=303)
    check(_redirect_path(headers).startswith("/login?next="), "登出后旧 Cookie 仍可访问页面")
    _, _, payload, _ = request("GET", "/api/v1/runbooks", cookie=admin_cookie, expected=401)
    check(payload.get("detail") == "authentication required", "登出后旧 Cookie 仍可访问 API")
    print("    override cleared (auto window: %s); logout revoked session; replay blocked (page 303, API 401)"
          % cw_after.get("label"))

    print("M3 SMOKE PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CheckFailure as exc:
        print("[FAIL] %s" % exc, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n[INTERRUPTED]", file=sys.stderr)
        sys.exit(130)
