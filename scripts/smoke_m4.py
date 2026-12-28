#!/usr/bin/env python3
"""DutyFlow M4 端到端验收脚本（仅标准库 + 本机 kubectl；在云主机 /opt/dutyflow 运行）。

覆盖链路（10 步，约 4–6 分钟）：
  1) healthz / readyz 与匿名拦截；
  2) 登录管理员与三个演示角色；确认 4 个预案；把 K8s 基线恢复到 v1-good（apply deploy/k8s）；
  3) 管理员设置今日 force_open 人工覆盖（解除交易时段冻结）；
  4) 注入坏版本 v2-bad（DEFAULT_LATENCY_MS=1500）+ 真实 /quote 流量 -> Prometheus/Alertmanager
     真实告警 -> 新事故（release=v2-bad，title 含 P99 延迟超过 800ms）；
  5) 生成 rollback-market-query 计划 -> 双人审批 -> 两个并发 execute 请求（仅一个成功）->
     等待执行器真实回滚 K8s Deployment 并验证 /quote 延迟 < 800ms；
  6) 校验 K8s revision 回退、/healthz 版本 v1-good、审计/时间线、告警恢复但事故保持 open；
  7) 故障演练：v3-bad -> v4-bad（上一版也是坏版）真实告警 -> 回滚后 /quote 仍超阈值 ->
     验证失败触发自动回滚（Nginx 维护页 503）-> rolled_back；
  8) 恢复：写回基线清单 v1-good -> 对同一事故执行 close-maintenance-page（双人审批）->
     入口恢复 200、/quote 恢复；
  9) RBAC 抽查（executor ServiceAccount 不得读/删 secrets、不得跨 namespace、不得删 Deployment）；
 10) 清除人工冻结覆盖 -> 登出 -> 旧 Cookie 重放被拦 -> 审计链最终校验。

用法（云主机 /opt/dutyflow，先完成 scripts/m4_k3s_install.sh 与 scripts/m4_k8s_prepare.sh）：
  python3 scripts/smoke_m4.py
  DUTYFLOW_ADMIN_PASSWORD=xxx python3 scripts/smoke_m4.py --alert-timeout 180
  BASE_URL=http://127.0.0.1:8080 python3 scripts/smoke_m4.py --query-base http://10.0.2.1:30002 --entry-base http://10.0.2.1:30080

前置条件：
- compose 9 服务（app/nginx/mysql/redis/rabbitmq/prometheus/alertmanager/notifier/演示面）运行中，
  且 Prometheus 的 market-query-k8s job 能抓到 10.0.2.1:30002；
- k3s 单节点运行中：Deployment market-query-svc / market-entry / executor 均 Ready；
- deploy/demo_users.txt 已生成（固定演示账号 oncall / approver1 / approver2）；
- 管理员密码运行时交互输入（不落盘），或通过 DUTYFLOW_ADMIN_PASSWORD 提供；
- 本机可执行 kubectl（k3s 安装脚本会安装 /usr/local/bin/kubectl）。

注意：脚本会真实改动 K8s（发布坏版本、回滚、维护页开关）并写入事故/审计；结束后自动恢复
v1-good 基线、关闭维护页、清除今天的人工冻结覆盖。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8080").rstrip("/")
QUERY_BASE = os.getenv("DUTYFLOW_QUERY_BASE", "http://10.0.2.1:30002").rstrip("/")
ENTRY_BASE = os.getenv("DUTYFLOW_ENTRY_BASE", "http://10.0.2.1:30080").rstrip("/")
KUBECTL = os.getenv("KUBECTL", "kubectl")
NAMESPACE = "dutyflow"
DEPLOYMENT = "market-query-svc"
ENTRY_DEPLOYMENT = "market-entry"
EXECUTOR_SA = "system:serviceaccount:dutyflow:dutyflow-executor"
SESSION_COOKIE = "dutyflow_session"
ALERT_TITLE = "行情查询接口 P99 延迟超过 800ms"
RUNBOOK_LIBRARY = [
    "close-maintenance-page",
    "inspect-market-query",
    "open-maintenance-page",
    "rollback-market-query",
]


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


def http_get(url, timeout=10):
    """直接 GET 一个非 DutyFlow 控制台地址（K8s NodePort），返回 (status, body)。"""
    req = urllib.request.Request(url, headers={"Accept": "application/json, text/html;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def try_http_get(url, timeout=5):
    try:
        return http_get(url, timeout=timeout)
    except Exception:
        return None, ""


def wait_for(label, probe, timeout, interval=2.0):
    deadline = time.time() + timeout
    last_error = None
    while time.time() < deadline:
        try:
            value = probe()
        except CheckFailure as exc:
            last_error = str(exc)
            value = None
        if value:
            return value
        time.sleep(interval)
    suffix = ("；最后错误：" + last_error) if last_error else ""
    raise CheckFailure("等待超时（%ss）：%s%s" % (timeout, label, suffix))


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
            "未找到演示账号文件 %s；请先在项目根目录执行：bash scripts/m3_prepare.sh" % path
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


# --------------------------------------------------------------------------- kubectl helpers


def kubectl(*args, check_rc=True, timeout=180):
    cmd = [KUBECTL, *args]
    env = dict(os.environ)
    # sudo/受限 shell 下 PATH 可能不含 /usr/local/bin（k3s 的 kubectl 所在位置）。
    env["PATH"] = os.pathsep.join(["/usr/local/bin", env.get("PATH", "/usr/sbin:/usr/bin:/sbin:/bin")])
    try:
        proc = subprocess.run(
            cmd, cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, env=env,
        )
    except FileNotFoundError:
        raise CheckFailure("找不到 kubectl（%s）；请先完成 scripts/m4_k3s_install.sh" % KUBECTL) from None
    except subprocess.TimeoutExpired:
        raise CheckFailure("kubectl %s 超时（%ss）" % (" ".join(args), timeout)) from None
    if check_rc and proc.returncode != 0:
        raise CheckFailure(
            "kubectl %s 失败（exit %d）：%s"
            % (" ".join(args), proc.returncode, (proc.stderr or proc.stdout or "").strip()[:400]),
        )
    return proc


def deployment_env(**kwargs):
    """读取 market-query-svc Deployment 容器 env 里的 APP_VERSION / DEFAULT_LATENCY_MS。"""
    proc = kubectl("-n", NAMESPACE, "get", "deployment", DEPLOYMENT, "-o", "json", **kwargs)
    try:
        obj = json.loads(proc.stdout)
        env = obj["spec"]["template"]["spec"]["containers"][0].get("env") or []
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise CheckFailure("解析 Deployment JSON 失败：%s" % exc) from None
    mapping = {item.get("name"): item.get("value") for item in env if isinstance(item, dict)}
    return mapping.get("APP_VERSION"), mapping.get("DEFAULT_LATENCY_MS")


def set_release(release: str, latency_ms: int, *, timeout=150):
    kubectl(
        "-n", NAMESPACE, "set", "env", "deployment/" + DEPLOYMENT,
        "APP_VERSION=" + release, "DEFAULT_LATENCY_MS=%d" % latency_ms,
        timeout=60,
    )
    kubectl("-n", NAMESPACE, "rollout", "status", "deployment/" + DEPLOYMENT, "--timeout=120s", timeout=timeout)


def reset_baseline(*, manifests_dir=None, only_names=None, timeout=180):
    """把 deploy/k8s 的基线清单 apply 回去：行情 v1-good、入口 normal、executor 不变。"""
    targets = []
    if only_names:
        for name in only_names:
            targets.extend(["-f", str(ROOT / "deploy" / "k8s" / name)])
    else:
        targets = ["-f", str(manifests_dir or (ROOT / "deploy" / "k8s"))]
    kubectl("apply", *targets, timeout=90)
    kubectl("-n", NAMESPACE, "rollout", "status", "deployment/" + DEPLOYMENT, "--timeout=120s", timeout=timeout)
    if not only_names:
        kubectl("-n", NAMESPACE, "rollout", "status", "deployment/" + ENTRY_DEPLOYMENT, "--timeout=120s", timeout=timeout)


def can_i(verb: str, resource: str, namespace: str = NAMESPACE) -> str:
    proc = kubectl(
        "auth", "can-i", verb, resource, "-n", namespace, "--as=" + EXECUTOR_SA,
        check_rc=False, timeout=30,
    )
    out = (proc.stdout or "").strip().splitlines()
    if out:
        return out[-1].strip().lower()
    return ((proc.stderr or proc.stdout or "").strip() or "error").lower()


# --------------------------------------------------------------------------- traffic


class Traffic:
    """持续以固定并发请求 /quote，让 Prometheus 有足够样本计算 P99。"""

    def __init__(self, url: str, threads: int = 2):
        self.url = url
        self.threads = threads
        self._stop = threading.Event()
        self._workers = []
        self._lock = threading.Lock()
        self.ok = 0
        self.errors = 0

    def start(self) -> None:
        for index in range(self.threads):
            worker = threading.Thread(target=self._run, name="traffic-%d" % index, daemon=True)
            worker.start()
            self._workers.append(worker)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                req = urllib.request.Request(self.url, headers={"Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    resp.read()
                with self._lock:
                    self.ok += 1
            except Exception:
                with self._lock:
                    self.errors += 1
            self._stop.wait(0.2)

    def stop(self) -> None:
        self._stop.set()
        for worker in self._workers:
            worker.join(timeout=10)
        self._workers = []

    def stats(self):
        with self._lock:
            return self.ok, self.errors


# --------------------------------------------------------------------------- domain helpers


def incident_payload(cookie: str, incident_id: int) -> dict:
    _, _, payload, _ = request("GET", "/api/v1/incidents/%d" % incident_id, cookie=cookie)
    return payload


def run_payload(cookie: str, run_id: int) -> dict:
    _, _, payload, _ = request("GET", "/api/v1/runbook-runs/%d" % run_id, cookie=cookie)
    return payload


def known_incident_ids(cookie: str) -> set:
    _, _, listing, _ = request("GET", "/api/v1/incidents?limit=200", cookie=cookie)
    check(isinstance(listing, list), "事故列表返回异常：%r" % (type(listing),))
    return {int(item["id"]) for item in listing}


def wait_incident_for_release(cookie: str, release: str, known_ids: set, timeout: int) -> dict:
    def probe():
        _, _, listing, _ = request("GET", "/api/v1/incidents?limit=200", cookie=cookie)
        for item in listing or []:
            if int(item["id"]) in known_ids:
                continue
            if item.get("service") != "market-query-svc":
                continue
            if ALERT_TITLE not in (item.get("title") or ""):
                continue
            _, _, detail, _ = request("GET", "/api/v1/incidents/%d" % int(item["id"]), cookie=cookie)
            for alert in detail.get("alerts") or []:
                labels = alert.get("labels_json") or {}
                if labels.get("release") == release and labels.get("alertname") == "HighLatency":
                    return detail
        return None

    return wait_for("release=%s 的真实告警事故" % release, probe, timeout, 3.0)


def entry_probe(expected_status: int, must_contain=None, must_not_contain=None):
    status, body = try_http_get(ENTRY_BASE + "/")
    if status != expected_status:
        return None
    if must_contain and must_contain not in body:
        return None
    if must_not_contain and must_not_contain in body:
        return None
    return body


def query_healthz():
    status, body = try_http_get(QUERY_BASE + "/healthz")
    if status != 200:
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return data if data.get("status") == "ok" else None


def steps_by_key(run: dict) -> dict:
    return {(step.get("phase"), step.get("step_id")): step for step in run.get("steps") or []}


def assert_steps(run: dict, expected: dict, context: str) -> dict:
    steps = steps_by_key(run)
    for key, status in expected.items():
        actual = (steps.get(key) or {}).get("status")
        check(actual == status, "%s：步骤 %s/%s 期望 %s，实际 %s" % (context, key[0], key[1], status, actual))
    return steps


def wait_run_terminal(cookie: str, run_id: int, timeout: int) -> dict:
    def probe():
        run = run_payload(cookie, run_id)
        return run if run.get("status") in ("succeeded", "failed", "rolled_back") else None

    return wait_for("计划 #%d 进入终态" % run_id, probe, timeout, 2.0)


def plan_and_approve(cookie_oncall: str, cookie_a1: str, cookie_a2: str, incident_id: int, runbook: str, *,
                     request_note: str, approve_note: str):
    _, _, planned, _ = request(
        "POST", "/api/v1/incidents/%d/runbooks/%s/plan" % (incident_id, runbook),
        cookie=cookie_oncall, body={}, expected=201,
    )
    run_id = int(planned["id"])
    check(planned.get("status") == "planned", "计划初始状态异常：%s" % planned.get("status"))
    _, _, requested, _ = request(
        "POST", "/api/v1/runbook-runs/%d/request-approval" % run_id,
        cookie=cookie_oncall, body={"note": request_note},
    )
    check(requested.get("status") == "pending_approval", "提交审批后状态异常：%s" % requested.get("status"))
    for label, cookie in (("approver1", cookie_a1), ("approver2", cookie_a2)):
        _, _, voted, _ = request(
            "POST", "/api/v1/runbook-runs/%d/approve" % run_id,
            cookie=cookie, body={"note": approve_note},
        )
        check(voted.get("approved_count") in (1, 2), "%s 审批后 approved_count 异常：%s" % (label, voted.get("approved_count")))
    approved = run_payload(cookie_oncall, run_id)
    check(approved.get("status") == "approved" and approved.get("approved_count") == 2,
          "四眼审批后状态异常：%s / %s" % (approved.get("status"), approved.get("approved_count")))
    return run_id


def concurrent_execute(cookie: str, run_id: int, note: str):
    barrier = threading.Barrier(2)
    results = []
    guard = threading.Lock()

    def worker():
        barrier.wait(timeout=15)
        try:
            status, _, payload, _ = request(
                "POST", "/api/v1/runbook-runs/%d/execute" % run_id, cookie=cookie,
                body={"note": note}, expected=(200, 409),
            )
        except CheckFailure as exc:
            status, payload = 0, {"detail": str(exc)}
        with guard:
            results.append((status, payload))

    threads = [threading.Thread(target=worker, name="exec-%d" % i) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=40)
    check(not any(thread.is_alive() for thread in threads), "并发执行请求线程超时")
    check(len(results) == 2, "并发执行请求返回数量异常：%r" % (results,))
    return sorted(results, key=lambda item: item[0])


def main(argv=None) -> int:
    global BASE_URL, QUERY_BASE, ENTRY_BASE, KUBECTL
    parser = argparse.ArgumentParser(description="DutyFlow M4 end-to-end smoke test (real alert -> runbook -> k3s executor)")
    parser.add_argument("--demo-users", default=DEMO_USERS_ENV or str(ROOT / "deploy" / "demo_users.txt"),
                        help="演示凭据文件（默认 deploy/demo_users.txt）")
    parser.add_argument("--base-url", default=BASE_URL, help="控制台地址，默认 %s" % BASE_URL)
    parser.add_argument("--query-base", default=QUERY_BASE, help="k3s 行情服务 NodePort，默认 %s" % QUERY_BASE)
    parser.add_argument("--entry-base", default=ENTRY_BASE, help="k3s 行情入口 NodePort，默认 %s" % ENTRY_BASE)
    parser.add_argument("--kubectl", default=KUBECTL, help="kubectl 可执行文件，默认 %s" % KUBECTL)
    parser.add_argument("--alert-timeout", type=int, default=180, help="等待真实告警建单的秒数（默认 180）")
    parser.add_argument("--exec-timeout", type=int, default=240, help="等待执行器终态的秒数（默认 240）")
    parser.add_argument("--resolve-timeout", type=int, default=120, help="等待告警恢复的秒数（默认 120）")
    args = parser.parse_args(argv)
    BASE_URL = args.base_url.rstrip("/")
    QUERY_BASE = args.query_base.rstrip("/")
    ENTRY_BASE = args.entry_base.rstrip("/")
    KUBECTL = args.kubectl
    if KUBECTL == "kubectl" and shutil.which("kubectl", path=os.environ.get("PATH", "")) is None:
        # 兜底：直接定位 k3s 安装器创建的 /usr/local/bin/kubectl。
        fallback = "/usr/local/bin/kubectl"
        if os.access(fallback, os.X_OK):
            KUBECTL = fallback

    total_steps = 10
    step = 0

    def start(title: str) -> None:
        nonlocal step
        step += 1
        print("[%d/%d] %s" % (step, total_steps, title), flush=True)

    run_stamp = utc_now().strftime("%Y%m%d%H%M%S")
    v2_release = "v2-bad-" + run_stamp
    v3_release = "v3-bad-" + run_stamp
    v4_release = "v4-bad-" + run_stamp
    demo_users = _read_demo_users(Path(args.demo_users))
    for name in ("oncall", "approver1", "approver2"):
        check(name in demo_users, "演示账号文件缺少 %s；请重新执行 bash scripts/m3_prepare.sh" % name)
    admin_password = _resolve_admin_password()

    print("DutyFlow M4 smoke test -> %s (k8s=%s, query=%s, entry=%s, run=%s)"
          % (BASE_URL, NAMESPACE, QUERY_BASE, ENTRY_BASE, run_stamp), flush=True)

    traffic = None
    override_set = False
    k8s_ready = False
    today = ""
    admin_cookie = ""
    try:
        # 1. health + anonymous gate
        start("healthz/readyz + anonymous gate")
        _, _, health, _ = request("GET", "/healthz")
        check(health.get("status") == "ok", "healthz 异常：%s" % health)
        _, _, ready, _ = request("GET", "/readyz")
        checks = ready.get("checks") or {}
        check(ready.get("status") == "ok" and checks.get("database") == "ok" and checks.get("dedupe") == "ok",
              "readyz 异常：%s" % ready)
        _, _, _, headers = request("GET", "/runbook-runs/1", accept="text/html", follow_redirects=False, expected=303)
        check(_redirect_path(headers).startswith("/login?next="), "匿名访问计划页未被拦截")
        _, _, payload, _ = request("GET", "/api/v1/config/change-window", expected=401)
        check(payload.get("detail") == "authentication required", "匿名访问冻结窗口 API 未返回 401")
        print("    readyz ok (dedupe_backend=%s); anonymous gate ok" % checks.get("dedupe_backend"), flush=True)

        # 2. login + baseline
        start("login + k3s baseline (4 runbooks, v1-good, entry 200)")
        admin_cookie = login(ADMIN_USERNAME, admin_password)
        oncall_cookie = login("oncall", demo_users["oncall"])
        approver1_cookie = login("approver1", demo_users["approver1"])
        approver2_cookie = login("approver2", demo_users["approver2"])
        _, _, library, _ = request("GET", "/api/v1/runbooks", cookie=oncall_cookie)
        names = sorted(item["name"] for item in library.get("runbooks") or [])
        check(names == RUNBOOK_LIBRARY, "预案库不符合预期：%s" % names)
        k8s_ready = True
        reset_baseline()
        health = wait_for("NodePort /healthz 返回 v1-good", lambda: (lambda d: d if d and d.get("version") == "v1-good" else None)(query_healthz()), 60, 2.0)
        entry_body = wait_for("行情入口返回 200（normal 模式）", lambda: entry_probe(200, must_not_contain="行情服务维护中"), 45, 2.0)
        check("maintenance" not in entry_body.lower() or "DutyFlow" in entry_body, "入口 200 但内容异常")
        print("    logins ok; runbooks=4; baseline v1-good; entry 200", flush=True)

        # 3. override force_open
        start("admin sets change-window override force_open")
        _, _, window, _ = request("GET", "/api/v1/config/change-window", cookie=admin_cookie)
        today = window.get("effective_date") or ""
        check(bool(today), "未取得今日 CST 日期：%s" % window)
        _, _, saved, _ = request(
            "PUT", "/api/v1/config/change-window/override", cookie=admin_cookie,
            body={"effective_date": today, "mode": "force_open", "note": "M4 smoke %s 放行" % run_stamp},
        )
        cw = saved.get("change_window") or {}
        check(saved.get("override", {}).get("mode") == "force_open", "force_open 覆盖未生效：%s" % saved)
        check(cw.get("frozen") is False and cw.get("reason_code") == "override_open",
              "force_open 后窗口状态异常：%s" % cw)
        override_set = True
        print("    override saved: frozen=%s reason=%s (today=%s)" % (cw.get("frozen"), cw.get("reason_code"), today), flush=True)

        # 4. inject bad release + real alert
        start("inject %s (1500ms) + traffic -> real Prometheus/Alertmanager incident" % v2_release)
        known_v2 = known_incident_ids(oncall_cookie)
        set_release(v2_release, 1500)
        traffic = Traffic(QUERY_BASE + "/quote?symbol=600519.SH", threads=2)
        traffic.start()
        incident_v2 = wait_incident_for_release(oncall_cookie, v2_release, known_v2, args.alert_timeout)
        incident_v2_id = int(incident_v2["id"])
        check(incident_v2.get("status") == "open", "新事故状态应为 open，实际：%s" % incident_v2.get("status"))
        check(incident_v2.get("title") == "market-query-svc: " + ALERT_TITLE,
              "事故标题异常：%s" % incident_v2.get("title"))
        firing = [
            alert for alert in incident_v2.get("alerts") or []
            if (alert.get("labels_json") or {}).get("release") == v2_release
        ]
        check(len(firing) == 1, "事故 %s 的告警数量异常：%d" % (incident_v2.get("incident_no"), len(firing)))
        alert_v2 = firing[0]
        labels = alert_v2.get("labels_json") or {}
        check(alert_v2.get("alertname") == "HighLatency" and alert_v2.get("severity") == "critical",
              "告警字段异常：%s / %s" % (alert_v2.get("alertname"), alert_v2.get("severity")))
        check(alert_v2.get("status") == "firing", "告警状态应为 firing，实际：%s" % alert_v2.get("status"))
        check(labels.get("service") == "market-query-svc" and labels.get("team") == "dutyflow",
              "告警 labels 异常：%s" % labels)
        ok_count, err_count = traffic.stats()
        print("    real incident %s (id=%d, release=%s) after %d ok / %d err /quote requests"
              % (incident_v2.get("incident_no"), incident_v2_id, v2_release, ok_count, err_count), flush=True)

        # 5. plan + four-eyes + concurrent execute -> succeeded
        start("plan rollback -> four-eyes -> concurrent execute (one wins) -> executor succeeds")
        run_v2_id = plan_and_approve(
            oncall_cookie, approver1_cookie, approver2_cookie, incident_v2_id, "rollback-market-query",
            request_note="M4 smoke：P99 超过 800ms，按预案回滚到上一版本",
            approve_note="已核对爆炸半径与回滚步骤，同意执行（M4 smoke）",
        )
        results = concurrent_execute(oncall_cookie, run_v2_id, "M4 smoke 并发执行请求")
        statuses = [status for status, _ in results]
        check(statuses == [200, 409], "并发 execute 期望 [200, 409]，实际：%s" % statuses)
        conflict_detail = str((results[1][1] or {}).get("detail", ""))
        check(conflict_detail.startswith("approval_required:"),
              "并发 execute 的 409 响应异常：%s" % conflict_detail)
        run_v2 = wait_run_terminal(oncall_cookie, run_v2_id, args.exec_timeout)
        check(run_v2.get("status") == "succeeded", "回滚计划未成功：%s（%s）" % (run_v2.get("status"), run_v2.get("execution_error")))
        check(run_v2.get("verification_passed") is True, "verification_passed 应为 True")
        check(run_v2.get("executed_by") == "executor:dutyflow", "executed_by 异常：%s" % run_v2.get("executed_by"))
        check(run_v2.get("execution_attempts") == 1, "execution_attempts 应为 1，实际：%s" % run_v2.get("execution_attempts"))
        steps = assert_steps(run_v2, {
            ("step", "s1"): "succeeded", ("step", "s2"): "succeeded", ("step", "s3"): "succeeded",
            ("verify", "v1"): "succeeded", ("verify", "v2"): "succeeded", ("rollback", "r1"): "skipped",
        }, "回滚执行")
        s1_result = steps[("step", "s1")].get("result") or {}
        s2_result = steps[("step", "s2")].get("result") or {}
        check(s1_result.get("app_version") == v2_release, "s1 读取到的版本应为 %s：%s" % (v2_release, s1_result.get("app_version")))
        check(s2_result.get("app_version") == "v1-good", "回滚后版本应为 v1-good：%s" % s2_result.get("app_version"))
        check(s2_result.get("from_revision") and s2_result.get("new_revision")
              and s2_result.get("new_revision") != s2_result.get("from_revision"),
              "rollout_undo revision 字段异常：%s" % s2_result)
        print("    run %s succeeded: rev %s -> %s (%s -> %s), rollback step skipped"
              % (run_v2.get("run_no"), s2_result.get("from_revision"), s2_result.get("new_revision"), v2_release, "v1-good"), flush=True)

        # 6. verify K8s state, audit/timeline, alert resolved
        start("verify K8s rollback, run page, audit/timeline and alert recovery")
        app_version, latency_env = deployment_env()
        check(app_version == "v1-good" and str(latency_env) == "0",
              "Deployment env 未回到基线：APP_VERSION=%s DEFAULT_LATENCY_MS=%s" % (app_version, latency_env))
        health = wait_for("NodePort /healthz 返回 v1-good", lambda: (lambda d: d if d and d.get("version") == "v1-good" else None)(query_healthz()), 30, 2.0)
        started = time.time()
        status, quote_body = http_get(QUERY_BASE + "/quote?symbol=600519.SH", timeout=10)
        elapsed_ms = int(round((time.time() - started) * 1000))
        check(status == 200, "/quote 回滚后返回 %s：%s" % (status, quote_body[:120]))
        check(elapsed_ms < 800, "/quote 回滚后仍慢：%dms（应 < 800ms）" % elapsed_ms)
        _, run_page, _, _ = request("GET", "/runbook-runs/%d" % run_v2_id, cookie=oncall_cookie, accept="text/html")
        check("执行完成，验证通过" in run_page, "成功页缺少「执行完成，验证通过」")
        check("data-watch-url" not in run_page, "终态页不应继续自动刷新")
        detail_v2 = incident_payload(oncall_cookie, incident_v2_id)
        actions = [row["action"] for row in detail_v2.get("audit") or []]
        for action in ("incident.created", "runbook.planned", "approval.requested", "approval.approved",
                       "runbook.execution_requested", "runbook.execution_started", "runbook.execution_succeeded"):
            check(action in actions, "事故 %s 审计链缺少 %s：%s" % (incident_v2.get("incident_no"), action, actions))
        check(actions.count("approval.approved") == 2, "应有 2 票审批通过审计：%s" % actions)
        events = [row["event_type"] for row in detail_v2.get("events") or []]
        for event_type in ("incident_created", "alert_received", "runbook_planned", "runbook_approval_requested",
                           "runbook_approval_recorded", "runbook_approved", "runbook_execution_requested",
                           "runbook_execution_started", "runbook_execution_succeeded"):
            check(event_type in events, "事故时间线缺少 %s：%s" % (event_type, events))

        def resolved_probe():
            detail = incident_payload(oncall_cookie, incident_v2_id)
            still_firing = [
                alert for alert in detail.get("alerts") or []
                if (alert.get("labels_json") or {}).get("release") == v2_release and alert.get("status") != "resolved"
            ]
            if still_firing:
                return None
            event_types = [row["event_type"] for row in detail.get("events") or []]
            if "alert_resolved" not in event_types:
                return None
            check(detail.get("status") == "open", "告警恢复不应自动关闭事故：%s" % detail.get("status"))
            return detail

        resolved_v2 = wait_for("release=%s 告警恢复（事故保持 open）" % v2_release, resolved_probe, args.resolve_timeout, 3.0)
        actions_after = [row["action"] for row in resolved_v2.get("audit") or []]
        check("alert.resolved" in actions_after, "告警恢复后事故审计缺少 alert.resolved：%s" % actions_after)
        _, _, verify, _ = request("GET", "/api/v1/audit/verify", cookie=oncall_cookie)
        check(verify.get("valid") is True, "审计链校验失败：%s" % verify)
        print("    /quote %dms; Deployment v1-good; alert resolved, incident stays open; audit valid (entries=%d)"
              % (elapsed_ms, verify.get("entries")), flush=True)

        # 7. failure drill: previous revision is also bad -> auto rollback to maintenance
        start("failure drill: %s then %s -> verification fails -> auto rollback (503 maintenance)" % (v3_release, v4_release))
        known_v3 = known_incident_ids(oncall_cookie)
        set_release(v3_release, 1500)
        incident_v3 = wait_incident_for_release(oncall_cookie, v3_release, known_v3, args.alert_timeout)
        incident_v3_id = int(incident_v3["id"])
        check(incident_v3.get("status") == "open", "v3-bad 事故状态异常：%s" % incident_v3.get("status"))
        known_v4 = known_incident_ids(oncall_cookie)
        set_release(v4_release, 1500)
        incident_v4 = wait_incident_for_release(oncall_cookie, v4_release, known_v4, args.alert_timeout)
        incident_v4_id = int(incident_v4["id"])
        check(incident_v4.get("status") == "open", "v4-bad 事故状态异常：%s" % incident_v4.get("status"))
        print("    bad releases alerted: v3=%s (id=%d), v4=%s (id=%d)"
              % (incident_v3.get("incident_no"), incident_v3_id, incident_v4.get("incident_no"), incident_v4_id), flush=True)

        run_v4_id = plan_and_approve(
            oncall_cookie, approver1_cookie, approver2_cookie, incident_v4_id, "rollback-market-query",
            request_note="M4 smoke 故障演练：回滚到上一版（仍为坏版）",
            approve_note="已核对演练影响与回滚步骤，同意执行（M4 smoke）",
        )
        _, _, requested, _ = request(
            "POST", "/api/v1/runbook-runs/%d/execute" % run_v4_id, cookie=oncall_cookie,
            body={"note": "M4 smoke 故障演练：按审批计划执行"},
        )
        check(requested.get("status") == "execution_requested", "故障演练 execute 状态异常：%s" % requested.get("status"))
        run_v4 = wait_run_terminal(oncall_cookie, run_v4_id, args.exec_timeout)
        check(run_v4.get("status") == "rolled_back",
              "故障演练计划应为 rolled_back，实际 %s（%s）" % (run_v4.get("status"), run_v4.get("execution_error")))
        check(run_v4.get("verification_passed") is False, "rolled_back 时 verification_passed 应为 False")
        rollback_reason = run_v4.get("rollback_reason") or ""
        check("响应耗时" in rollback_reason and "超过阈值 800ms" in rollback_reason,
              "rollback_reason 未包含耗时阈值信息：%s" % rollback_reason)
        check(run_v4.get("executed_by") == "executor:dutyflow", "rolled_back executed_by 异常：%s" % run_v4.get("executed_by"))
        steps_v4 = assert_steps(run_v4, {
            ("step", "s1"): "succeeded", ("step", "s2"): "succeeded", ("step", "s3"): "succeeded",
            ("verify", "v1"): "succeeded", ("verify", "v2"): "failed", ("rollback", "r1"): "succeeded",
        }, "故障演练回滚")
        check("响应耗时" in (steps_v4[("verify", "v2")].get("error") or ""),
              "v2 步骤错误信息异常：%s" % steps_v4[("verify", "v2")].get("error"))
        app_version, latency_env = deployment_env()
        check(app_version == v3_release and str(latency_env) == "1500",
              "回滚到坏版后 env 应停在 %s/1500：%s/%s" % (v3_release, app_version, latency_env))
        maintenance_body = wait_for("行情入口进入维护页（503）", lambda: entry_probe(503, must_contain="行情服务维护中"), 30, 2.0)
        check("回滚验证中" in maintenance_body, "维护页未包含本次止损说明（回滚验证中）")
        _, page_v4, _, _ = request("GET", "/runbook-runs/%d" % run_v4_id, cookie=oncall_cookie, accept="text/html")
        for text in ("验证失败，已自动回滚止损", "已自动回滚止损", "维护"):
            check(text in page_v4, "rollback 页缺少：%s" % text)
        detail_v4 = incident_payload(oncall_cookie, incident_v4_id)
        actions_v4 = [row["action"] for row in detail_v4.get("audit") or []]
        for action in ("runbook.planned", "approval.requested", "approval.approved", "runbook.execution_requested",
                       "runbook.execution_started", "runbook.rollback_started", "runbook.execution_rolled_back"):
            check(action in actions_v4, "故障演练事故审计缺少 %s：%s" % (action, actions_v4))
        check("runbook.execution_succeeded" not in actions_v4, "故障演练不应出现 runbook.execution_succeeded")
        events_v4 = [row["event_type"] for row in detail_v4.get("events") or []]
        for event_type in ("runbook_execution_started", "runbook_rollback_started", "runbook_rollback_succeeded",
                           "runbook_execution_rolled_back"):
            check(event_type in events_v4, "故障演练事故时间线缺少 %s：%s" % (event_type, events_v4))
        _, _, verify, _ = request("GET", "/api/v1/audit/verify", cookie=oncall_cookie)
        check(verify.get("valid") is True, "故障演练后审计链校验失败：%s" % verify)
        print("    run %s rolled_back: verify failed (%s), maintenance 503 (%s), audit valid (entries=%d)"
              % (run_v4.get("run_no"), rollback_reason[:48], app_version, verify.get("entries")), flush=True)

        # 8. recovery: baseline v1-good + close-maintenance-page
        start("recover: baseline v1-good + close-maintenance-page -> entry 200")
        reset_baseline(only_names=["30-market-query-svc.yaml"])
        health = wait_for("NodePort /healthz 返回 v1-good", lambda: (lambda d: d if d and d.get("version") == "v1-good" else None)(query_healthz()), 45, 2.0)
        run_close_id = plan_and_approve(
            oncall_cookie, approver1_cookie, approver2_cookie, incident_v4_id, "close-maintenance-page",
            request_note="M4 smoke：坏版本已清除，关闭维护页恢复行情入口",
            approve_note="已确认行情服务恢复 v1-good，同意关闭维护页（M4 smoke）",
        )
        _, _, requested, _ = request(
            "POST", "/api/v1/runbook-runs/%d/execute" % run_close_id, cookie=oncall_cookie,
            body={"note": "M4 smoke 恢复：按审批计划关闭维护页"},
        )
        check(requested.get("status") == "execution_requested", "关闭维护页 execute 状态异常：%s" % requested.get("status"))
        run_close = wait_run_terminal(oncall_cookie, run_close_id, args.exec_timeout)
        check(run_close.get("status") == "succeeded",
              "关闭维护页计划未成功：%s（%s）" % (run_close.get("status"), run_close.get("execution_error")))
        check(run_close.get("verification_passed") is True, "关闭维护页 verification_passed 应为 True")
        assert_steps(run_close, {
            ("step", "s1"): "succeeded", ("step", "s2"): "succeeded", ("step", "s3"): "succeeded",
            ("verify", "v1"): "succeeded", ("verify", "v2"): "succeeded", ("rollback", "r1"): "skipped",
        }, "关闭维护页")
        wait_for("行情入口恢复 200", lambda: entry_probe(200, must_not_contain="行情服务维护中"), 30, 2.0)
        started = time.time()
        status, quote_body = http_get(QUERY_BASE + "/quote?symbol=600519.SH", timeout=10)
        elapsed_ms = int(round((time.time() - started) * 1000))
        check(status == 200 and elapsed_ms < 800, "/quote 恢复异常：HTTP %s，%dms" % (status, elapsed_ms))
        _, page_close, _, _ = request("GET", "/runbook-runs/%d" % run_close_id, cookie=oncall_cookie, accept="text/html")
        check("执行完成，验证通过" in page_close, "关闭维护页成功页缺少「执行完成，验证通过」")
        detail_v4b = incident_payload(oncall_cookie, incident_v4_id)
        actions_v4b = [row["action"] for row in detail_v4b.get("audit") or []]
        check("runbook.execution_succeeded" in actions_v4b, "恢复计划缺少 runbook.execution_succeeded：%s" % actions_v4b)
        events_v4b = [row["event_type"] for row in detail_v4b.get("events") or []]
        check("runbook_execution_succeeded" in events_v4b, "恢复计划时间线缺少 runbook_execution_succeeded")
        print("    entry 200 again; /quote %dms; close-maintenance run %s succeeded" % (elapsed_ms, run_close.get("run_no")), flush=True)

        # 9. RBAC spot checks
        start("RBAC spot checks for executor ServiceAccount")
        rbac_expected = [
            ("get", "secrets", NAMESPACE, "no"),
            ("delete", "secrets", NAMESPACE, "no"),
            ("list", "pods", NAMESPACE, "yes"),
            ("patch", "deployments", NAMESPACE, "yes"),
            ("delete", "deployments", NAMESPACE, "no"),
            ("patch", "configmaps/market-entry-conf", NAMESPACE, "yes"),
            ("patch", "configmaps/other-conf", NAMESPACE, "no"),
            ("list", "pods", "default", "no"),
        ]
        for verb, resource, namespace, expected_answer in rbac_expected:
            answer = can_i(verb, resource, namespace)
            check(answer == expected_answer,
                  "RBAC 越界：%s %s -n %s 期望 %s，实际 %s" % (verb, resource, namespace, expected_answer, answer))
        print("    RBAC ok: secrets denied, pods list ok, deployments patch ok, configmap scoped, cross-ns denied", flush=True)

        # 10. clear override, logout, old cookie replay, final audit verify
        start("clear override, logout, old-cookie replay blocked, final audit verify")
        _, _, cleared, _ = request(
            "DELETE", "/api/v1/config/change-window/override?effective_date=" + urllib.parse.quote(today),
            cookie=admin_cookie,
        )
        check(cleared.get("cleared") is True, "清除冻结覆盖未生效：%s" % cleared)
        cw_after = cleared.get("change_window") or {}
        check(cw_after.get("override_mode") is None, "清除后 override_mode 应为空：%s" % cw_after.get("override_mode"))
        override_set = False
        _, _, window_after, _ = request("GET", "/api/v1/config/change-window", cookie=oncall_cookie)
        check(window_after.get("override_mode") is None, "清除后窗口仍显示人工覆盖：%s" % window_after.get("override_mode"))
        _, _, _, headers = request("GET", "/logout", cookie=admin_cookie, accept="text/html", follow_redirects=False, expected=303)
        check(_redirect_path(headers) == "/login", "登出后未跳转登录页")
        _, _, _, headers = request("GET", "/approvals", cookie=admin_cookie, accept="text/html", follow_redirects=False, expected=303)
        check(_redirect_path(headers).startswith("/login?next="), "登出后旧 Cookie 仍可访问页面")
        _, _, denied, _ = request("GET", "/api/v1/runbooks", cookie=admin_cookie, expected=401)
        check(denied.get("detail") == "authentication required", "登出后旧 Cookie 仍可访问 API")
        _, _, verify, _ = request("GET", "/api/v1/audit/verify", cookie=oncall_cookie)
        check(verify.get("valid") is True and verify.get("entries", 0) >= 20, "最终审计链校验失败：%s" % verify)
        ok_count, err_count = traffic.stats()
        traffic.stop()
        traffic = None
        print("    override cleared (auto window: %s); logout revoked; replay blocked; audit valid (entries=%d); traffic ok=%d err=%d"
              % (window_after.get("label"), verify.get("entries"), ok_count, err_count), flush=True)

        print("M4 SMOKE PASSED", flush=True)
        return 0
    finally:
        if traffic is not None:
            traffic.stop()
        if override_set and admin_cookie:
            try:
                request("DELETE", "/api/v1/config/change-window/override?effective_date=" + urllib.parse.quote(today),
                        cookie=admin_cookie, expected=(200, 401, 404))
                print("    cleanup: change-window override cleared", flush=True)
            except Exception as exc:
                print("    cleanup warning: 清除冻结覆盖失败：%s" % exc, file=sys.stderr)
        if k8s_ready:
            try:
                reset_baseline(only_names=["20-market-entry.yaml", "30-market-query-svc.yaml"], timeout=120)
                print("    cleanup: k8s baseline applied (entry normal, market-query v1-good)", flush=True)
            except Exception as exc:
                print("    cleanup warning: 恢复 K8s 基线失败：%s" % exc, file=sys.stderr)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CheckFailure as exc:
        print("[FAIL] %s" % exc, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n[INTERRUPTED]", file=sys.stderr)
        sys.exit(130)
