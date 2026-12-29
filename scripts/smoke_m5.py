#!/usr/bin/env python3
"""DutyFlow M5 端到端验收脚本（仅标准库；可在云主机 /opt/dutyflow 或本地运行）。

覆盖链路（10 步，约 40–90 秒，不触发任何 K8s / Nginx 动作）：
  1) healthz / readyz 与匿名拦截（/replay 页面、回放 API、证据 API、复盘 Markdown）；
  2) 登录管理员；挑选一条“含执行步骤”的最新事故（优先已执行/已回滚/已失败）；
  3) 回放 API：分层、计数、时间排序、UTC/CST 双时区、审计链与导出记录；只读不追加审计；
  4) 回放页面 / 复盘台账 / 事故页入口 / 复盘 Markdown（含下载头、免责声明、无自动刷新）；
  5) 只读角色（审批人）：页面只读、PUT 403、表单被拦回 forbidden_role；
  6) 值班员保存复盘：非法载荷 422 → 保存成功 → 幂等 → 表单 POST → 审计 postmortem.updated；
  7) 证据包 JSON：manifest 7 文件、逐文件 SHA-256、bundle / manifest 哈希、导出记录与审计；
  8) 证据包 ZIP：8 项（7 文件 + manifest.json）、哈希重算、manifest 与审计一致；
  9) 非法 format 422、缺失事故 404；
 10) 登出 → 旧 Cookie 被拦 → 最终审计链校验（篡改定位与缺失状态行由 pytest 覆盖，云端不做破坏性测试）。

用法（云主机 /opt/dutyflow，app 已升级到 M5 并完成迁移 005）：
  python3 scripts/smoke_m5.py
  DUTYFLOW_ADMIN_PASSWORD=xxx python3 scripts/smoke_m5.py
  BASE_URL=http://127.0.0.1:8080 python3 scripts/smoke_m5.py --incident-id 14

前置条件：
- compose 服务运行中、迁移 005 已应用、管理员与演示账号可登录；
- deploy/demo_users.txt 存在（oncall / approver2 的固定演示密码）；
- 管理员密码运行时交互输入（不落盘），或通过 DUTYFLOW_ADMIN_PASSWORD 提供。

注意：脚本会为选中的事故补齐人工复盘字段（5 项全部填写）、追加 postmortem.updated 与两次
evidence.exported 审计并生成 2 条导出记录；不会修改事故状态、计划、审批、执行记录或审计链历史，
也不会触发任何 K8s / Nginx 动作。重复运行只会追加新的导出记录。
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import io
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8080").rstrip("/")
SESSION_COOKIE = "dutyflow_session"
LAYER_KEYS = ["all", "event", "approval", "execution", "governance", "audit"]
LAYER_ORDER = {"event": 0, "approval": 1, "execution": 2, "governance": 3, "audit": 4}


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
ADMIN_USERNAME = os.getenv("DUTYFLOW_ADMIN_USERNAME") or _DOTENV.get("ADMIN_USERNAME") or "opsadmin"
ADMIN_PASSWORD_ENV = os.getenv("DUTYFLOW_ADMIN_PASSWORD") or ""
DEMO_USERS_ENV = os.getenv("DUTYFLOW_DEMO_USERS") or ""


class CheckFailure(RuntimeError):
    pass


def check(condition, message):
    if not condition:
        raise CheckFailure(message)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def request(method, path, *, body=None, form=None, token=None, cookie=None, headers=None,
            expected=200, follow_redirects=True, accept="application/json", timeout=30):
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
    raw_text = raw.decode("utf-8", errors="replace")
    try:
        payload = json.loads(raw_text) if raw_text else {}
    except json.JSONDecodeError:
        payload = {}
    expected_codes = (expected,) if isinstance(expected, int) else expected
    if status not in expected_codes:
        raise CheckFailure("%s %s 期望 HTTP %s，实际 %s: %s" % (method, path, expected_codes, status, raw_text[:400]))
    return status, raw_text, payload, resp_headers, raw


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
        raise CheckFailure("未找到演示账号文件 %s；请先在项目根目录执行：bash scripts/m3_prepare.sh" % path)
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        if name.strip() and value.strip():
            users[name.strip()] = value.strip()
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
    _, _, _, headers, _ = request(
        "POST", "/login", form={"username": username, "password": password, "next": "/"},
        expected=303, follow_redirects=False, accept="text/html",
    )
    check(_redirect_path(headers) == "/", "登录 %s 后未跳转到 /：%s" % (username, _redirect_path(headers)))
    cookie = _session_cookie(headers)
    check(cookie.startswith(SESSION_COOKIE + "="), "登录 %s 未返回会话 Cookie" % username)
    return cookie


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _audit_verify(cookie: str) -> dict:
    _, _, payload, _, _ = request("GET", "/api/v1/audit/verify", cookie=cookie)
    return payload


def _audit_actions(cookie: str, incident_id: int) -> list:
    _, _, detail, _, _ = request("GET", "/api/v1/incidents/%d" % incident_id, cookie=cookie)
    return [row.get("action") for row in (detail.get("audit") or [])]


def _pick_incident(cookie: str, forced_id=None) -> tuple:
    """返回 (incident_id, incident_no, replay)。优先选最新且含执行步骤的已终结计划。"""
    if forced_id is not None:
        _, _, replay, _, _ = request("GET", "/api/v1/incidents/%d/replay" % forced_id, cookie=cookie)
        return forced_id, replay["incident"]["incident_no"], replay
    _, _, listing, _, _ = request("GET", "/api/v1/incidents", cookie=cookie)
    check(isinstance(listing, list), "GET /api/v1/incidents 未返回列表：%s" % str(listing)[:200])
    items = sorted(listing, key=lambda item: (item.get("created_at_utc") or item.get("created_at") or "", item.get("id") or 0), reverse=True)
    check(bool(items), "事故列表为空，无法验收回放/复盘；请先跑一条演练或 smoke_m4")
    fallback = None
    for item in items:
        incident_id = item.get("id")
        if not isinstance(incident_id, int):
            continue
        _, _, replay, _, _ = request("GET", "/api/v1/incidents/%d/replay" % incident_id, cookie=cookie)
        runs = replay.get("runs") or []
        if runs and any(run.get("steps") for run in runs):
            if any(run.get("status") in ("succeeded", "rolled_back", "failed", "executing", "verifying") for run in runs):
                return incident_id, replay["incident"]["incident_no"], replay
            if fallback is None:
                fallback = (incident_id, replay["incident"]["incident_no"], replay)
    if fallback is not None:
        return fallback
    first = items[0]
    incident_id = first.get("id")
    _, _, replay, _, _ = request("GET", "/api/v1/incidents/%d/replay" % incident_id, cookie=cookie)
    return incident_id, replay["incident"]["incident_no"], replay


def _check_manifest_hashes(manifest: dict, files: dict) -> None:
    check(manifest.get("schema") == "dutyflow.evidence/v1", "manifest.schema 异常：%s" % manifest.get("schema"))
    check(manifest.get("file_count") == 7, "manifest.file_count 应为 7：%s" % manifest.get("file_count"))
    listed = manifest.get("files") or []
    check(len(listed) == 7, "manifest.files 长度应为 7：%d" % len(listed))
    digest_material = ""
    total_bytes = 0
    for entry in listed:
        path = entry.get("path")
        check(path in files, "manifest 列出的文件 %s 不在导出文件中" % path)
        raw = files[path]
        raw_bytes = raw if isinstance(raw, bytes) else str(raw).encode("utf-8")
        check(entry.get("bytes") == len(raw_bytes), "%s 字节数与 manifest 不一致：%s != %s" % (path, len(raw_bytes), entry.get("bytes")))
        check(entry.get("sha256") == _sha256_bytes(raw_bytes), "%s SHA-256 与 manifest 不一致" % path)
        check(bool(entry.get("kind")) and bool(entry.get("description")), "%s 缺少 kind/description" % path)
        digest_material += path + "\0" + entry["sha256"] + "\n"
        total_bytes += entry["bytes"]
    check(manifest.get("bundle_bytes") == total_bytes, "manifest.bundle_bytes 与文件字节和不一致")
    check(manifest.get("bundle_sha256") == hashlib.sha256(digest_material.encode("utf-8")).hexdigest(),
          "manifest.bundle_sha256 与按 path\\0sha256\\n 重算结果不一致")


def main(argv=None) -> int:
    global BASE_URL
    parser = argparse.ArgumentParser(description="DutyFlow M5 end-to-end smoke test (replay -> postmortem -> evidence bundle)")
    parser.add_argument("--demo-users", default=DEMO_USERS_ENV or str(ROOT / "deploy" / "demo_users.txt"),
                        help="演示凭据文件（默认 deploy/demo_users.txt）")
    parser.add_argument("--base-url", default=BASE_URL, help="控制台地址，默认 %s" % BASE_URL)
    parser.add_argument("--incident-id", type=int, default=None, help="指定事故 ID（默认自动挑选最新含执行步骤的事故）")
    args = parser.parse_args(argv)
    BASE_URL = args.base_url.rstrip("/")

    total_steps = 10
    step = 0

    def start(title: str) -> None:
        nonlocal step
        step += 1
        print("[%d/%d] %s" % (step, total_steps, title), flush=True)

    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    demo_users = _read_demo_users(Path(args.demo_users))
    for name in ("oncall", "approver2"):
        check(name in demo_users, "演示账号文件缺少 %s；请重新执行 bash scripts/m3_prepare.sh" % name)
    admin_password = _resolve_admin_password()
    print("DutyFlow M5 smoke test -> %s (run=%s)" % (BASE_URL, run_stamp), flush=True)

    admin_cookie = ""
    try:
        # 1. health + anonymous gate
        start("healthz/readyz + anonymous gate")
        _, _, health, _, _ = request("GET", "/healthz")
        check(health.get("status") == "ok", "healthz 异常：%s" % health)
        _, _, ready, _, _ = request("GET", "/readyz")
        checks = ready.get("checks") or {}
        check(ready.get("status") == "ok" and checks.get("database") == "ok" and checks.get("dedupe") == "ok",
              "readyz 异常：%s" % ready)
        _, _, _, headers, _ = request("GET", "/replay", accept="text/html", follow_redirects=False, expected=303)
        check(_redirect_path(headers).startswith("/login?next="), "/replay 匿名未跳转登录：%s" % _redirect_path(headers))
        _, _, _, headers, _ = request("GET", "/incidents/1/replay", accept="text/html", follow_redirects=False, expected=303)
        check(_redirect_path(headers).startswith("/login?next="), "/incidents/1/replay 匿名未跳转登录")
        for api_path in ("/api/v1/incidents/1/replay", "/api/v1/incidents/1/postmortem.md",
                         "/api/v1/incidents/1/evidence?format=json"):
            _, _, payload, _, _ = request("GET", api_path, expected=401)
            check(payload.get("detail") == "authentication required", "匿名访问 %s 未返回 401" % api_path)
        print("    readyz ok (dedupe_backend=%s); anonymous replay/evidence/postmortem gate ok" % checks.get("dedupe_backend"), flush=True)

        # 2. login + pick incident
        start("login admin + pick incident with executed run")
        admin_cookie = login(ADMIN_USERNAME, admin_password)
        incident_id, incident_no, replay = _pick_incident(admin_cookie, args.incident_id)
        runs = replay.get("runs") or []
        exec_runs = [run for run in runs if run.get("steps")]
        check(bool(exec_runs), "事故 %s 没有带执行步骤的处置计划，无法验收执行回放；可先跑 smoke_m4 或指定 --incident-id" % incident_no)
        terminal_run = exec_runs[0]
        for run in exec_runs:
            if run.get("status") in ("succeeded", "rolled_back", "failed"):
                terminal_run = run
                break
        print("    incident %s (#%d); runs=%d (with steps=%d); focus run=%s status=%s"
              % (incident_no, incident_id, len(runs), len(exec_runs), terminal_run.get("run_no"), terminal_run.get("status")), flush=True)

        # 3. replay API content + read-only
        start("replay API: layers, counts, dual timezone, audit chain, read-only")
        check(bool(replay.get("disclaimer")), "回放缺少免责声明")
        timeline = replay.get("timeline") or []
        check(len(timeline) >= 1, "回放时间线为空")
        layer_map = {layer.get("key"): layer for layer in (replay.get("layers") or [])}
        check(list(layer_map) == LAYER_KEYS, "回放分层 keys 异常：%s" % list(layer_map))
        counts = replay["incident"]["counts"]
        by_layer = {key: [item for item in timeline if item.get("layer") == key] for key in LAYER_ORDER}
        narrative = sum(len(by_layer[key]) for key in ("event", "approval", "execution", "governance"))
        check(replay.get("narrative_count") == narrative == layer_map["all"]["count"],
              "叙事层计数不一致：narrative=%s all=%s 实际=%d" % (replay.get("narrative_count"), layer_map["all"]["count"], narrative))
        for key in LAYER_KEYS[1:]:
            check(layer_map[key]["count"] == len(by_layer[key]), "层 %s 计数不一致" % key)
        check(counts.get("audit") == len(by_layer["audit"]), "counts.audit 与审计层条数不一致")
        check(counts.get("runs") == len(runs), "counts.runs 与 runs 数不一致")
        step_count = sum(len(run.get("steps") or []) for run in runs)
        check(counts.get("steps") == step_count, "counts.steps 与步骤总数不一致")
        order = [(_parse_utc(item["at_utc"]), LAYER_ORDER[item["layer"]]) for item in timeline]
        check(order == sorted(order), "回放时间线未按 (时间, 层序) 升序排列")
        for item in timeline:
            check(item.get("at_utc") and item.get("at_cst"), "时间线条目缺少双时区字段")
            delta = _parse_utc(item["at_cst"]) - _parse_utc(item["at_utc"])
            check(delta == timedelta(hours=8), "时间线条目 CST 与 UTC 差不是 8 小时：%s" % item.get("id"))
        audit = replay.get("audit") or {}
        check(audit.get("valid") is True and audit.get("broken_at") is None, "回放中的审计链校验未通过：%s" % audit)
        check(audit.get("entries", 0) >= 1 and audit.get("chain_tip"), "回放缺少审计链尾信息")
        check(isinstance(replay.get("postmortem"), dict) and "has_record" in replay["postmortem"], "回放缺少 postmortem 视图")
        check(isinstance(replay.get("exports"), list), "回放缺少 exports 列表")
        check(any(item.get("title") in ("执行完成并通过验证", "验证未通过，自动回滚止损", "执行失败，需人工介入") for item in by_layer["execution"]),
              "回放执行层缺少终态条目");
        entries_before = _audit_verify(admin_cookie).get("entries")
        request("GET", "/api/v1/incidents/%d/replay" % incident_id, cookie=admin_cookie)
        request("GET", "/incidents/%d/replay" % incident_id, cookie=admin_cookie, accept="text/html")
        request("GET", "/api/v1/incidents/%d/postmortem.md" % incident_id, cookie=admin_cookie, accept="text/markdown")
        entries_after = _audit_verify(admin_cookie).get("entries")
        check(entries_after == entries_before, "只读回放/复盘读取不应追加审计：%s -> %s" % (entries_before, entries_after))
        print("    timeline=%d (narrative=%d, audit=%d; event=%d approval=%d execution=%d governance=%d); audit valid entries=%d; read-only ok"
              % (len(timeline), narrative, len(by_layer["audit"]), len(by_layer["event"]), len(by_layer["approval"]),
                 len(by_layer["execution"]), len(by_layer["governance"]), audit.get("entries")), flush=True)

        # 4. pages + markdown
        start("replay page, replay ledger, incident entry and postmortem Markdown")
        _, html, _, _, _ = request("GET", "/incidents/%d/replay" % incident_id, cookie=admin_cookie, accept="text/html")
        for needle in ("data-page=\"replay\"", "data-replay", "只读回放", "READ-ONLY REPLAY",
                       "回放是记录重放，不是重新执行", "不会触发任何 K8s / Nginx 动作",
                       "data-replay-foot-text", "data-replay-prev", "data-replay-toggle", "data-replay-next",
                       "复盘记录", "证据包与整链校验", "postmortem-form", f"/incidents/{incident_id}/postmortem"):
            check(needle in html, "回放页缺少关键内容：%s" % needle)
        check(html.count('data-replay-layer="') == 6, "回放页层筛选 chip 应为 6 个：%d" % html.count('data-replay-layer="'))
        check("data-watch-url" not in html, "回放页不应启用自动刷新（data-watch-url）")
        check("/api/v1/incidents/%d/replay" % incident_id in html, "回放页缺少回放 JSON 链接")
        _, ledger, _, _, _ = request("GET", "/replay", cookie=admin_cookie, accept="text/html")
        for needle in ("复盘台账", "事故复盘台账", "replay-ledger-table", incident_no):
            check(needle in ledger, "复盘台账缺少关键内容：%s" % needle)
        check("回放与复盘" in ledger, "导航缺少回放与复盘")
        _, incident_html, _, _, _ = request("GET", "/incidents/%d" % incident_id, cookie=admin_cookie, accept="text/html")
        check("/incidents/%d/replay" % incident_id in incident_html and "回放与复盘" in incident_html, "事故页缺少回放入口")
        _, md, _, md_headers, _ = request("GET", "/api/v1/incidents/%d/postmortem.md" % incident_id,
                                           cookie=admin_cookie, accept="text/markdown")
        for needle in ("## 1. 摘要", "## 2. 影响范围", "## 3. 时间线", "## 4. 根因分析", "## 5. 处置动作与验证",
                       "## 6. 审计与证据", "## 7. 改进项", "## 8. 缺失项", "审计链校验：**有效**"):
            check(needle in md, "复盘 Markdown 缺少章节：%s" % needle)
        check(incident_no in md, "复盘 Markdown 缺少事故编号")
        _, _, _, dl_headers, _ = request("GET", "/api/v1/incidents/%d/postmortem.md?download=1" % incident_id,
                                          cookie=admin_cookie, accept="text/markdown")
        disposition = dl_headers.get("Content-Disposition", "")
        check("attachment" in disposition and incident_no in disposition, "复盘 Markdown 下载头异常：%s" % disposition)
        print("    replay page (6 layer chips, no auto refresh, form present); ledger; incident entry; markdown %d chars + download header" % len(md), flush=True)

        # 5. approver read-only + 403
        start("approver read-only: page readonly, PUT 403, form redirected forbidden_role")
        approver_cookie = login("approver2", demo_users["approver2"])
        _, a_html, _, _, _ = request("GET", "/incidents/%d/replay" % incident_id, cookie=approver_cookie, accept="text/html")
        check("只读回放" in a_html and "当前角色只读查看" in a_html, "审批人回放页缺少只读提示")
        check("postmortem-form" not in a_html and "pm-input" not in a_html, "审批人页面不应出现保存复盘表单")
        _, _, denied, _, _ = request("PUT", "/api/v1/incidents/%d/postmortem" % incident_id,
                                     cookie=approver_cookie, body={"root_cause": "越权写入"}, expected=403)
        check(bool(denied.get("detail")), "审批人 PUT 复盘未返回错误详情")
        _, _, _, headers, _ = request("POST", "/incidents/%d/postmortem" % incident_id, cookie=approver_cookie,
                                      form={"root_cause": "越权表单"}, follow_redirects=False, expected=303, accept="text/html")
        forbidden_path = _redirect_path(headers)
        check(forbidden_path.startswith("/incidents/%d/replay?notice=forbidden_role" % incident_id),
              "审批人表单未跳回 forbidden_role：%s" % forbidden_path)
        _, notice_html, _, _, _ = request("GET", forbidden_path, cookie=approver_cookie, accept="text/html")
        check("无权" in notice_html or "权限不足" in notice_html, "forbidden_role 页面缺少无权提示")
        _, _, after_denied, _, _ = request("GET", "/api/v1/incidents/%d/replay" % incident_id, cookie=approver_cookie)
        check(after_denied["postmortem"]["root_cause"] != "越权写入", "审批人越权写入意外生效")
        print("    approver2: readonly page, PUT 403, form -> forbidden_role; no unauthorized change", flush=True)

        # 6. oncall saves postmortem (invalid -> valid -> idempotent -> form)
        start("oncall saves postmortem: 422 validation, save + audit, idempotent, form POST")
        oncall_cookie = login("oncall", demo_users["oncall"])
        pm_before = request("GET", "/api/v1/incidents/%d/replay" % incident_id, cookie=oncall_cookie)[2]["postmortem"]
        put_path = "/api/v1/incidents/%d/postmortem" % incident_id
        _, _, bad, _, _ = request("PUT", put_path, cookie=oncall_cookie, body={"unknown": "x"}, expected=422)
        check(bool(bad.get("detail")), "未知字段未返回 422 详情")
        request("PUT", put_path, cookie=oncall_cookie, body={"root_cause": "x" * 4001}, expected=422)
        request("PUT", put_path, cookie=oncall_cookie, body={"owner": "x" * 65}, expected=422)
        pm_payload = {
            "impact_note": "行情查询接口 P99 延迟在 800ms 阈值上方持续约 15 秒，期间 /quote 请求成功但耗时明显上升；"
                           "影响范围为演示行情入口（k3s NodePort 30080），无客户数据与持久化数据变更。",
            "root_cause": "演示服务 market-query-svc 新版本将默认延迟注入调高（如 1500ms），叠加合成行情查询耗时后超过 P99 告警阈值；"
                          "发布前未在预发环境执行延迟基线检查。",
            "response_review": "Alertmanager 告警自动建档后，值班员确认接手；按 rollback-market-query 预案完成 dry-run、双人四眼审批，"
                               "执行器回滚 K8s Deployment 并验证 /healthz 与 /quote；验证失败时自动打开 Nginx 维护页止损。"
                               "（M5 验收轮次 %s）" % run_stamp,
            "action_items": "1) 发布流水线增加 P99 延迟基线门禁；2) 新版本发布后自动执行 60 秒金丝雀观察；3) 将延迟注入开关纳入变更审批清单。",
            "owner": "oncall",
        }
        actions_before = _audit_actions(oncall_cookie, incident_id)
        entries_before = _audit_verify(oncall_cookie).get("entries")
        _, _, saved, _, _ = request("PUT", put_path, cookie=oncall_cookie, body=pm_payload)
        check(saved.get("missing_fields") == [], "补齐 5 项后 missing_fields 应为空：%s" % saved.get("missing_fields"))
        check(len(saved.get("changed_fields") or []) >= 1, "首次保存应有 changed_fields：%s" % saved.get("changed_fields"))
        actions_after = _audit_actions(oncall_cookie, incident_id)
        check("postmortem.updated" in actions_after, "保存复盘未写入 postmortem.updated 审计")
        check(actions_after.count("postmortem.updated") == actions_before.count("postmortem.updated") + 1,
              "postmortem.updated 审计条数未按 +1 增加")
        entries_after = _audit_verify(oncall_cookie).get("entries")
        check(entries_after == entries_before + 1, "保存复盘后审计链总条数未 +1：%s -> %s" % (entries_before, entries_after))
        # 幂等：完全相同的内容再 PUT 一次，不写库、不写审计。
        _, _, again, _, _ = request("PUT", put_path, cookie=oncall_cookie, body=pm_payload)
        check(again.get("changed_fields") == [], "重复保存相同内容应 changed_fields=[]：%s" % again.get("changed_fields"))
        check(_audit_actions(oncall_cookie, incident_id).count("postmortem.updated") == actions_after.count("postmortem.updated"),
              "幂等保存不应追加 postmortem.updated 审计")
        check(_audit_verify(oncall_cookie).get("entries") == entries_after, "幂等保存不应追加任何审计")
        # 表单 POST：同样的内容 -> 303 notice=postmortem_saved。#postmortem 锚点由浏览器处理。
        _, _, _, headers, _ = request("POST", "/incidents/%d/postmortem" % incident_id, cookie=oncall_cookie,
                                      form=pm_payload, follow_redirects=False, expected=303, accept="text/html")
        saved_path = _redirect_path(headers)
        check(saved_path.startswith("/incidents/%d/replay?notice=postmortem_saved" % incident_id),
              "表单保存未跳转 postmortem_saved：%s" % saved_path)
        _, saved_html, _, _, _ = request("GET", saved_path, cookie=oncall_cookie, accept="text/html")
        check("复盘已保存" in saved_html, "保存后的回放页缺少「复盘已保存」notice")
        check("pm-missing-note" not in saved_html and "复盘已完成" in saved_html, "补齐后复盘状态应显示已完成")
        # Markdown 与回放读取：待补充消失、人工字段出现、缺失项为空。
        _, md2, _, _, _ = request("GET", "/api/v1/incidents/%d/postmortem.md" % incident_id, cookie=oncall_cookie, accept="text/markdown")
        check("以下人工字段尚未填写" not in md2, "补齐后 Markdown 仍标记人工字段未填写")
        check(pm_payload["root_cause"] in md2 and pm_payload["action_items"] in md2, "Markdown 未包含人工填写内容")
        check("无：复盘人工字段已填写完整。" in md2, "Markdown 缺失项应显示已填写完整")
        replay2 = request("GET", "/api/v1/incidents/%d/replay" % incident_id, cookie=oncall_cookie)[2]
        check(replay2["postmortem"]["has_record"] is True and replay2["postmortem"]["missing_fields"] == [],
              "回放 postmortem 视图未反映已补齐：%s" % replay2["postmortem"].get("missing_fields"))
        print("    validation 422; save changed=%s; audit +1; idempotent; form notice saved; markdown complete"
              % (saved.get("changed_fields"),), flush=True)

        # 7. evidence JSON
        start("evidence JSON: manifest hashes, audit verify at export, record + audit")
        ev_path = "/api/v1/incidents/%d/evidence" % incident_id
        entries_before = _audit_verify(oncall_cookie).get("entries")
        exports_before = len(request("GET", "/api/v1/incidents/%d/replay" % incident_id, cookie=oncall_cookie)[2]["exports"])
        _, _, ev, ev_headers, _ = request("GET", ev_path + "?format=json&download=1", cookie=oncall_cookie)
        check(ev_headers.get("Content-Type", "").startswith("application/json"), "JSON 导出 Content-Type 异常")
        disposition = ev_headers.get("Content-Disposition", "")
        check("attachment" in disposition and incident_no in disposition and ev.get("export_no", "") in disposition,
              "JSON 导出下载头异常：%s" % disposition)
        check(ev.get("schema") == "dutyflow.evidence.response/v1", "evidence 响应 schema 异常：%s" % ev.get("schema"))
        export_no = ev.get("export_no") or ""
        check(export_no.startswith("EV-"), "导出编号异常：%s" % export_no)
        check(ev.get("file_count") == 7 and len(ev.get("files") or {}) == 7, "导出文件数应为 7")
        manifest = ev.get("manifest") or {}
        manifest_json = ev.get("manifest_json") or ""
        check(bool(manifest_json) and json.loads(manifest_json) == manifest, "manifest_json 与 manifest 不一致")
        check(ev.get("manifest_sha256") == _sha256_bytes(manifest_json.encode("utf-8")), "manifest_sha256 与 manifest_json 不一致")
        check(manifest.get("export_no") == export_no, "manifest.export_no 与响应不一致")
        check(manifest.get("audit_valid_at_export") is True, "导出时审计链未标记有效")
        check((manifest.get("audit") or {}).get("valid") is True, "manifest.audit.valid 应为 true")
        check((ev.get("audit") or {}).get("valid") is True and (ev.get("audit") or {}).get("broken_at") is None,
              "导出响应的审计校验未通过")
        check(ev.get("audit_append_skipped") is False, "审计链有效时不应 skip evidence.exported 追加")
        check(ev.get("missing_fields") == [], "补齐复盘后导出 missing_fields 应为空：%s" % ev.get("missing_fields"))
        _check_manifest_hashes(manifest, ev.get("files") or {})
        files = ev.get("files") or {}
        check(manifest.get("bundle_bytes") == ev.get("bundle_bytes") and manifest.get("bundle_sha256") == ev.get("bundle_sha256"),
              "响应顶层 bundle 摘要与 manifest 不一致")
        incident_doc = json.loads(files["incident.json"])
        check(incident_doc["incident"]["incident_no"] == incident_no, "incident.json 事故编号不一致")
        timeline_doc = json.loads(files["timeline.json"])
        check(timeline_doc.get("narrative_count") == (manifest.get("evidence") or {}).get("narrative_count"),
              "timeline.json narrative_count 与 manifest 不一致")
        verify_doc = json.loads(files["audit_verify.json"])
        check(verify_doc.get("valid") is True and verify_doc.get("broken_at") is None, "audit_verify.json 校验未通过")
        check("## 1. 摘要" in files["postmortem.md"] and pm_payload["root_cause"] in files["postmortem.md"],
              "证据包 postmortem.md 缺少摘要或人工内容")
        entries_after = _audit_verify(oncall_cookie).get("entries")
        check(entries_after == entries_before + 1, "导出 JSON 后审计链总条数未 +1：%s -> %s" % (entries_before, entries_after))
        actions = _audit_actions(oncall_cookie, incident_id)
        check(actions.count("evidence.exported") >= 1, "导出未写入 evidence.exported 审计")
        replay3 = request("GET", "/api/v1/incidents/%d/replay" % incident_id, cookie=oncall_cookie)[2]
        check(replay3["exports"][0]["export_no"] == export_no and replay3["exports"][0]["format"] == "json",
              "回放 exports 未出现本次 JSON 导出")
        check(len(replay3["exports"]) == exports_before + 1, "回放 exports 条数未 +1")
        print("    export %s: 7 files; bundle=%s manifest=%s; audit valid at export; entries %d -> %d"
              % (export_no, (ev.get("bundle_sha256") or "")[:12], (ev.get("manifest_sha256") or "")[:12], entries_before, entries_after), flush=True)

        # 8. evidence ZIP
        start("evidence ZIP: 8 entries, hashes re-verified, audit consistent")
        entries_before = _audit_verify(oncall_cookie).get("entries")
        _, _, _, zip_headers, zip_raw = request("GET", ev_path + "?format=zip&download=1", cookie=oncall_cookie)
        check(zip_headers.get("Content-Type", "").startswith("application/zip"), "ZIP 导出 Content-Type 异常")
        disposition = zip_headers.get("Content-Disposition", "")
        check("attachment" in disposition and disposition.endswith('.zip"') and incident_no in disposition,
              "ZIP 导出下载头异常：%s" % disposition)
        check(zip_raw[:2] == b"PK", "ZIP 响应不是合法 ZIP 文件")
        archive = zipfile.ZipFile(io.BytesIO(zip_raw))
        names = archive.namelist()
        expected_names = {"incident.json", "timeline.json", "runs.json", "audit_incident.json", "audit_chain.json",
                          "audit_verify.json", "postmortem.md", "manifest.json"}
        check(len(names) == 8 and set(names) == expected_names, "ZIP 内容应为 7 文件 + manifest.json：%s" % names)
        manifest_bytes = archive.read("manifest.json")
        manifest2 = json.loads(manifest_bytes.decode("utf-8"))
        check(manifest2 == json.loads(manifest_bytes.decode("utf-8")), "manifest.json 解析异常")
        check(manifest2.get("schema") == "dutyflow.evidence/v1", "ZIP manifest.schema 异常")
        check(manifest2.get("audit_valid_at_export") is True and (manifest2.get("audit") or {}).get("valid") is True,
              "ZIP manifest 审计状态异常")
        check(manifest2.get("missing_fields") == [], "ZIP manifest missing_fields 应为空")
        zip_files = {name: archive.read(name) for name in names if name != "manifest.json"}
        _check_manifest_hashes(manifest2, zip_files)
        verify_doc2 = json.loads(zip_files["audit_verify.json"])
        check(verify_doc2.get("valid") is True and verify_doc2.get("broken_at") is None, "ZIP audit_verify.json 校验未通过")
        check("## 1. 摘要" in zip_files["postmortem.md"].decode("utf-8"), "ZIP postmortem.md 缺少摘要")
        actions = _audit_actions(oncall_cookie, incident_id)
        # 通过 evidence.exported 审计核对本次 ZIP 的 manifest 摘要（manifest 自身不存 manifest_sha256）。
        _, _, detail, _, _ = request("GET", "/api/v1/incidents/%d" % incident_id, cookie=oncall_cookie)
        exported_rows = [row for row in (detail.get("audit") or []) if row.get("action") == "evidence.exported"]
        check(bool(exported_rows), "导出后事故详情缺少 evidence.exported 审计")
        zip_export_no = manifest2.get("export_no") or ""
        check(zip_export_no.startswith("EV-") and zip_export_no != export_no, "ZIP 导出编号应独立：%s" % zip_export_no)
        zip_payload = None
        for row in exported_rows:
            payload = row.get("payload") or row.get("payload_json") or {}
            if payload.get("export_no") == zip_export_no:
                zip_payload = payload
                break
        check(zip_payload is not None, "未找到本次 ZIP 的 evidence.exported 审计载荷")
        check(zip_payload.get("manifest_sha256") == _sha256_bytes(manifest_bytes), "审计载荷 manifest_sha256 与 ZIP manifest.json 不一致")
        check(zip_payload.get("bundle_sha256") == manifest2.get("bundle_sha256"), "审计载荷 bundle_sha256 与 manifest 不一致")
        check(zip_payload.get("format") == "zip" and zip_payload.get("file_count") == 7, "ZIP 审计载荷 format/file_count 异常")
        entries_after = _audit_verify(oncall_cookie).get("entries")
        check(entries_after == entries_before + 1, "导出 ZIP 后审计链总条数未 +1：%s -> %s" % (entries_before, entries_after))
        replay4 = request("GET", "/api/v1/incidents/%d/replay" % incident_id, cookie=oncall_cookie)[2]
        check(replay4["exports"][0]["export_no"] == zip_export_no and replay4["exports"][0]["format"] == "zip",
              "回放 exports 未出现本次 ZIP 导出")
        check(any(row.get("actor") == "user:oncall" for row in exported_rows), "evidence.exported 审计操作者应为 user:oncall")
        print("    export %s: zip 8 entries; all sha256 re-verified; manifest sha matches audit; entries %d -> %d"
              % (zip_export_no, entries_before, entries_after), flush=True)

        # 9. invalid format + missing incident
        start("invalid format and missing incident handling")
        _, _, bad_fmt, _, _ = request("GET", ev_path + "?format=xml", cookie=oncall_cookie, expected=422)
        check(bad_fmt.get("detail") == "format 仅支持 json 或 zip", "非法 format 错误信息异常：%s" % bad_fmt)
        for missing_path in ("/api/v1/incidents/999999/replay", "/api/v1/incidents/999999/postmortem.md",
                             "/api/v1/incidents/999999/evidence?format=json"):
            request("GET", missing_path, cookie=oncall_cookie, expected=404)
        request("GET", "/incidents/999999/replay", cookie=oncall_cookie, accept="text/html", expected=404)
        request("PUT", "/api/v1/incidents/999999/postmortem", cookie=oncall_cookie, body={"owner": "x"}, expected=404)
        # 审计链里不该出现 999999 的脏记录。
        audit_after_missing = _audit_verify(oncall_cookie)
        check(audit_after_missing.get("valid") is True, "404 请求后审计链异常：%s" % audit_after_missing)
        print("    format=xml -> 422; missing incident -> 404/404/404/404; audit still valid", flush=True)

        # 10. logout + old cookie replay + final verify
        start("logout, old-cookie replay blocked, final audit verify")
        for label, cookie in (("admin", admin_cookie), ("oncall", oncall_cookie)):
            _, _, _, headers, _ = request("GET", "/logout", cookie=cookie, accept="text/html", follow_redirects=False, expected=303)
            check(_redirect_path(headers) == "/login", "%s 登出后未跳转登录页" % label)
        _, _, _, headers, _ = request("GET", "/replay", cookie=admin_cookie, accept="text/html", follow_redirects=False, expected=303)
        check(_redirect_path(headers).startswith("/login?next="), "登出后旧 Cookie 仍可访问 /replay")
        _, _, payload, _, _ = request("GET", "/api/v1/incidents/%d/replay" % incident_id, cookie=admin_cookie, expected=401)
        check(payload.get("detail") == "authentication required", "登出后旧 Cookie 仍可访问回放 API")
        _, _, payload, _, _ = request("GET", ev_path + "?format=json", cookie=oncall_cookie, expected=401)
        check(payload.get("detail") == "authentication required", "登出后旧 Cookie 仍可访问证据 API")
        _, _, verify, _, _ = request("GET", "/api/v1/audit/verify", cookie=approver_cookie)
        check(verify.get("valid") is True and verify.get("broken_at") is None, "最终审计链校验失败：%s" % verify)
        check(verify.get("entries", 0) >= entries_after, "审计链条数回退：%s" % verify.get("entries"))
        print("    logout revoked sessions; old cookies blocked (page 303 + API 401); audit valid entries=%d"
              % verify.get("entries"), flush=True)

        print("M5 SMOKE PASSED", flush=True)
        print("    事故 %s (#%d)：回放 %d 条（叙事 %d + 审计 %d）；复盘已补齐；JSON %s / ZIP %s 导出并校验通过"
              % (incident_no, incident_id, len(timeline), narrative, len(by_layer["audit"]), export_no, zip_export_no), flush=True)
        return 0
    finally:
        if admin_cookie:
            try:
                request("GET", "/logout", cookie=admin_cookie, accept="text/html", follow_redirects=False, expected=(303, 401))
            except Exception:
                pass


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CheckFailure as exc:
        print("[FAIL] %s" % exc, flush=True)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n[ABORTED] 用户中断", flush=True)
        sys.exit(130)
