#!/usr/bin/env python3
"""DutyFlow M6 演示基线造数（宿主机运行：stdlib + kubectl）。

在已清空的演示库上重建 3 个有代表性的真实事故，覆盖「告警 -> 事故 -> ack/回滚/审批 ->
k3s/Nginx 执行与自动回滚 -> 复盘 -> 证据包」完整链路，供 5–8 分钟演示与作品集截图：

  A. 已恢复（INC-A）：k8s 注入 v2-bad(1500ms) -> 合成 HighLatency(critical) 告警建单 ->
     ack -> rollback 计划 -> 双人审批 -> 执行器回滚到 v1-good（succeeded）-> 同组告警
     resolved（事故保持 open）-> 值班员 resolve -> 复盘 5 字段全填 -> 导出 ZIP 证据包。
  B. 待处置（INC-B）：合成 ErrorRateHigh(warning) 建单、不 ack -> 生成 open-maintenance-page
     计划 -> 提交审批停在 0/2（不投票）：审批队列留 1 张可审批卡片，控制台显示
     「1 份处置计划等待审批」。
  C. 处理中（INC-C）：k8s 依次注入 v3-bad、v4-bad（各 1500ms）-> 合成 HighLatency 建单 ->
     ack -> rollback 计划（回滚到上一版本 v3-bad，仍超阈值）-> 双人审批 -> 执行器验证失败
     自动回滚：r1 打开 Nginx 维护页（入口 503）-> rolled_back -> 恢复 Deployment 为
     v1-good -> close-maintenance-page 计划/审批/执行 -> succeeded（入口 200）-> 复盘只填
     「影响补充 + 根因分析」（待补充 3 项）-> 导出 JSON 证据包。

预期终态：控制台 全部 3 / 待处置 1 / 处理中 1 / 已恢复 1；审批队列 待审批 1；复盘台账
事故 3 / 已完成 1 / 待补充 2 / 导出 2；k3s v1-good、维护页 normal、临时冻结覆盖已清。

安全与前置：
  * 仅用于演示/测试环境；要求库里 0 事故（否则请先 bash scripts/demo_reset.sh --yes）。
  * 需要 root 或可执行 kubectl（自动把 /usr/local/bin 加入 PATH），并能访问
    127.0.0.1:8080 / 9090 / 9093 / 10.0.2.1:30002 / 10.0.2.1:30080。
  * 演示账号与密码读 deploy/demo_users.txt（不进仓库）；管理员密码交互输入，或用环境变量
    DUTYFLOW_ADMIN_PASSWORD 传入。
  * 造数期间临时在 Alertmanager 创建 6 分钟静默（避免真实告警多建事故），结束前轮询
    Prometheus 确认本批 release 无活动告警后删除静默；失败可由 --skip-silence 跳过。
  * 若正处交易时段（冻结窗口），脚本会用管理员把当天临时覆盖为 force_open，结束/失败时
    无条件清除覆盖，恢复自动冻结。
  * 无论成功失败，finally 都会 kubectl apply 基线（v1-good + normal）、清覆盖、处理静默。

用法（云主机 /opt/dutyflow，root）：
    python3 scripts/demo_seed.py --dry-run      # 只打印将要执行的步骤
    python3 scripts/demo_seed.py                # 造 3 个事故（约 1.5–2.5 分钟）
    bash scripts/demo_reset.sh --yes            # 一步「清空 + 造数」（推荐演示前执行）
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE = "http://127.0.0.1:8080"
DEFAULT_QUERY_BASE = "http://10.0.2.1:30002"
DEFAULT_ENTRY_BASE = "http://10.0.2.1:30080"
DEFAULT_PROM = "http://127.0.0.1:9090"
DEFAULT_AM = "http://127.0.0.1:9093"
DEFAULT_DEMO_USERS = ROOT / "deploy" / "demo_users.txt"
DEFAULT_ENV_FILE = ROOT / ".env"
NAMESPACE = "dutyflow"
DEPLOYMENT = "market-query-svc"
TERMINAL_RUN_STATUSES = ("succeeded", "rolled_back", "failed", "expired", "rejected", "cancelled")


# --------------------------------------------------------------------------- errors


class SeedFailure(RuntimeError):
    """可预期的步骤失败：打印后由 finally 清理并退出 1。"""


class ApiError(SeedFailure):
    def __init__(self, method: str, path: str, status: int, body: str):
        self.method = method
        self.path = path
        self.status = status
        self.body = body
        super().__init__("%s %s -> HTTP %s: %s" % (method, path, status, body))


# --------------------------------------------------------------------------- small utils


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def short(text: Any, limit: int = 240) -> str:
    value = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def load_env_file(path: Path) -> Dict[str, str]:
    """极简 .env 解析（KEY=VALUE，忽略空行/注释，去掉成对引号）；不存在返回空。"""
    values: Dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def read_demo_users(path: Path) -> Dict[str, str]:
    """读取 deploy/demo_users.txt 的「用户名=密码」行；缺失时返回空字典。"""
    users: Dict[str, str] = {}
    if not path.exists():
        return users
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        username, password = line.split("=", 1)
        username = username.strip()
        password = password.strip()
        if username and password:
            users[username] = password
    return users


def header(headers: Dict[str, str], name: str) -> str:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return ""


# --------------------------------------------------------------------------- HTTP client


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401, ANN001
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect())
_DEFAULT_OPENER = urllib.request.build_opener()


def raw_request(
    method: str,
    url: str,
    *,
    body: Any = None,
    form: Optional[Dict[str, str]] = None,
    headers: Optional[Dict[str, str]] = None,
    cookie: Optional[str] = None,
    timeout: float = 20.0,
    follow_redirects: bool = True,
) -> Tuple[int, Dict[str, str], bytes]:
    """发一个 HTTP 请求，返回 (status, headers, bytes)；4xx/5xx 不抛异常，连接失败抛 SeedFailure。"""
    hdrs: Dict[str, str] = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    if cookie:
        hdrs["Cookie"] = cookie
    data: Optional[bytes] = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        else:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
    elif method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
        data = b""
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    opener = _DEFAULT_OPENER if follow_redirects else _NO_REDIRECT_OPENER
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status), dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read()
        except Exception:  # noqa: BLE001
            payload = b""
        return int(exc.code), dict(exc.headers.items() if exc.headers else {}), payload
    except Exception as exc:  # noqa: BLE001 - URLError / timeout / socket 等
        raise SeedFailure("请求失败 %s %s：%s" % (method.upper(), url, exc))


def http_get(url: str, timeout: float = 8.0) -> Tuple[int, Dict[str, str], bytes]:
    """无认证 GET（用于入口/健康/观测端点），永不抛异常，失败返回 status=0。"""
    try:
        req = urllib.request.Request(url, headers={"Accept": "*/*"}, method="GET")
        with _DEFAULT_OPENER.open(req, timeout=timeout) as resp:
            return int(resp.status), dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read()
        except Exception:  # noqa: BLE001
            payload = b""
        return int(exc.code), dict(exc.headers.items() if exc.headers else {}), payload
    except Exception:  # noqa: BLE001
        return 0, {}, b""


class Api:
    """带会话 Cookie 的 JSON API 客户端（每个角色一个实例）。"""

    def __init__(self, base_url: str, label: str = "api"):
        self.base_url = base_url.rstrip("/")
        self.label = label
        self.cookie: Optional[str] = None

    def login(self, username: str, password: str) -> None:
        status, headers, payload = raw_request(
            "POST",
            self.base_url + "/login",
            form={"username": username, "password": password, "next": "/"},
            follow_redirects=False,
            timeout=15.0,
        )
        location = header(headers, "location")
        set_cookie = header(headers, "set-cookie")
        if status != 303 or "dutyflow_session=" not in set_cookie:
            raise SeedFailure(
                "账号 %s 登录失败（HTTP %s，Location=%s，body=%s）"
                % (username, status, short(location, 80), short(payload.decode("utf-8", "replace"), 140))
            )
        self.cookie = set_cookie.split(";", 1)[0].strip()
        if not self.cookie:
            raise SeedFailure("账号 %s 登录响应缺少 dutyflow_session Cookie" % username)

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        expected: Sequence[int] = (200,),
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 30.0,
    ) -> Tuple[int, Dict[str, str], bytes]:
        status, resp_headers, payload = raw_request(
            method,
            self.base_url + path,
            body=body,
            headers=headers,
            cookie=self.cookie,
            timeout=timeout,
        )
        if status not in expected:
            text = payload.decode("utf-8", "replace")
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict) and parsed.get("detail") is not None:
                    text = json.dumps(parsed["detail"], ensure_ascii=False)
            except ValueError:
                pass
            raise ApiError(method.upper(), path, status, short(text, 320))
        return status, resp_headers, payload

    def get_json(self, path: str, *, expected: Sequence[int] = (200,), timeout: float = 30.0) -> Any:
        _, _, payload = self.request("GET", path, expected=expected, timeout=timeout)
        return _parse_json(path, payload)

    def post_json(
        self,
        path: str,
        body: Any = None,
        *,
        expected: Sequence[int] = (200,),
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 30.0,
    ) -> Any:
        _, _, payload = self.request("POST", path, body=body, expected=expected, headers=headers, timeout=timeout)
        return _parse_json(path, payload)

    def put_json(self, path: str, body: Any = None, *, expected: Sequence[int] = (200,)) -> Any:
        _, _, payload = self.request("PUT", path, body=body, expected=expected)
        return _parse_json(path, payload)

    def delete_json(self, path: str, *, expected: Sequence[int] = (200,)) -> Any:
        _, _, payload = self.request("DELETE", path, expected=expected)
        return _parse_json(path, payload)

    def get_bytes(self, path: str, *, expected: Sequence[int] = (200,), timeout: float = 90.0) -> Tuple[int, Dict[str, str], bytes]:
        return self.request("GET", path, expected=expected, timeout=timeout)


def _parse_json(path: str, payload: bytes) -> Any:
    if not payload:
        return None
    try:
        return json.loads(payload.decode("utf-8"))
    except ValueError:
        raise SeedFailure("响应不是合法 JSON（%s）：%s" % (path, short(payload.decode("utf-8", "replace"), 180)))


# --------------------------------------------------------------------------- kubectl


class Kubectl:
    def __init__(self, binary: str = "kubectl"):
        self.binary = binary or "kubectl"
        self.env = os.environ.copy()
        self.env["PATH"] = "/usr/local/bin:/usr/local/sbin:" + self.env.get("PATH", "")

    def run(self, *args: str, timeout: int = 180, check: bool = True) -> subprocess.CompletedProcess:
        cmd = [self.binary, *args]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=self.env)
        except FileNotFoundError:
            raise SeedFailure("未找到 kubectl（%s）：请确认 k3s 已安装且 /usr/local/bin 在 PATH 中" % self.binary)
        except subprocess.TimeoutExpired:
            raise SeedFailure("kubectl 超时（%ss）：%s" % (timeout, " ".join(cmd)))
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise SeedFailure("kubectl 失败（rc=%d）：%s -> %s" % (proc.returncode, " ".join(args), short(detail, 320)))
        return proc

    def apply_baseline(self, namespace: str = NAMESPACE) -> None:
        self.run("-n", namespace, "apply", "-f", "deploy/k8s")
        self.run("-n", namespace, "rollout", "status", "deployment/market-query-svc", "--timeout=120s")
        self.run("-n", namespace, "rollout", "status", "deployment/market-entry", "--timeout=120s")

    def set_release(self, release: str, latency_ms: int, namespace: str = NAMESPACE) -> None:
        self.run(
            "-n", namespace, "set", "env", "deployment/" + DEPLOYMENT,
            "APP_VERSION=" + release,
            "DEFAULT_LATENCY_MS=" + str(latency_ms),
        )
        self.run("-n", namespace, "rollout", "status", "deployment/" + DEPLOYMENT, "--timeout=120s")


# --------------------------------------------------------------------------- waits and probes


def wait_for(label: str, probe, timeout: float = 60.0, interval: float = 2.0):
    """轮询 probe() 直到返回真值；超时抛 SeedFailure。返回 probe 的真值。"""
    deadline = time.monotonic() + timeout
    last: Any = None
    while True:
        last = probe()
        if last:
            return last
        if time.monotonic() > deadline:
            raise SeedFailure("等待超时（%ss）：%s" % (int(timeout), label))
        time.sleep(interval)


def health_version(query_base: str) -> Optional[str]:
    status, _, payload = http_get(query_base.rstrip("/") + "/healthz", timeout=5.0)
    if status != 200:
        return None
    try:
        data = json.loads(payload.decode("utf-8"))
    except ValueError:
        return None
    return data.get("version")


def entry_ready(entry_base: str, version: str = "v1-good") -> bool:
    """入口返回 200 且 JSON 中 version 为期望值（容忍 JSON 空格差异）。"""
    status, _ct, payload = entry_info(entry_base)
    if status != 200:
        return False
    compact = payload.replace(b" ", b"")
    return (('"version":"%s"' % version).encode("utf-8")) in compact


def entry_info(entry_base: str) -> Tuple[int, str, bytes]:
    status, headers, payload = http_get(entry_base.rstrip("/") + "/", timeout=6.0)
    return status, header(headers, "content-type"), payload


def prom_active_alerts(prom_url: str) -> Optional[List[Dict[str, Any]]]:
    """返回 Prometheus 活动告警 labels 列表；请求失败返回 None（未知）。"""
    status, _, payload = http_get(prom_url.rstrip("/") + "/api/v1/alerts", timeout=8.0)
    if status != 200:
        return None
    try:
        data = json.loads(payload.decode("utf-8"))
        alerts = data.get("data", {}).get("alerts", [])
        return [a for a in alerts if isinstance(a, dict) and a.get("state") in ("firing", "pending")]
    except (ValueError, AttributeError):
        return None


def create_silence(am_url: str, seconds: int = 360) -> Optional[str]:
    """创建临时静默（HighLatency|ErrorRateHigh 六分钟），返回 silenceID；失败返回 None。"""
    now = utcnow()
    body = {
        "matchers": [
            {"name": "alertname", "value": "HighLatency|ErrorRateHigh", "isRegex": True, "isEqual": True}
        ],
        "startsAt": iso(now),
        "endsAt": iso(now + timedelta(seconds=seconds)),
        "createdBy": "dutyflow-demo-seed",
        "comment": "DutyFlow M6 演示造数：临时静默真实告警，避免多建事故；脚本结束自动删除（最多 6 分钟自动过期）。",
    }
    status, _, payload = raw_request("POST", am_url.rstrip("/") + "/api/v2/silences", body=body, timeout=10.0)
    if status not in (200, 201):
        return None
    try:
        return str(json.loads(payload.decode("utf-8")).get("silenceID") or "") or None
    except ValueError:
        return None


def delete_silence(am_url: str, silence_id: str) -> bool:
    status, _, _ = raw_request("DELETE", am_url.rstrip("/") + "/api/v2/silence/" + urllib.parse.quote(silence_id), timeout=10.0)
    return status in (200, 204)


# --------------------------------------------------------------------------- webhook helpers


def webhook_payload(
    *,
    alertname: str,
    severity: str,
    run: str,
    fingerprint: str,
    release: str,
    summary: str,
    description: str,
    starts_at: str,
    status: str = "firing",
    ends_at: Optional[str] = None,
    instance: str = "market-query-svc-7d9c:9102",
) -> Dict[str, Any]:
    """构造与 Alertmanager webhook v4 同形的载荷；同一事故的 firing/resolved 用同一 groupKey 与 fingerprint。"""
    labels = {
        "alertname": alertname,
        "service": "market-query-svc",
        "severity": severity,
        "release": release,
        "instance": instance,
    }
    annotations = {"summary": summary, "description": description}
    group_key = "alertname=%s,service=market-query-svc,run=%s" % (alertname, run)
    alert = {
        "status": status,
        "labels": labels,
        "annotations": annotations,
        "startsAt": starts_at,
        "endsAt": ends_at or "0001-01-01T00:00:00Z",
        "generatorURL": "http://prometheus:9090/graph",
        "fingerprint": fingerprint,
    }
    return {
        "version": "4",
        "groupKey": group_key,
        "status": status,
        "receiver": "dutyflow",
        "groupLabels": {"alertname": alertname, "service": "market-query-svc"},
        "commonLabels": labels,
        "commonAnnotations": annotations,
        "externalURL": "http://alertmanager:9093",
        "alerts": [alert],
    }


def send_webhook(api: Api, token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    response = api.post_json(
        "/api/v1/webhooks/alertmanager",
        payload,
        headers={"Authorization": "Bearer " + token},
    )
    if not isinstance(response, dict):
        raise SeedFailure("webhook 响应异常：%s" % short(response, 120))
    return response


# --------------------------------------------------------------------------- runbook helpers


def create_plan(oncall: Api, incident_id: int, runbook: str) -> Tuple[int, Dict[str, Any]]:
    plan = oncall.post_json(
        "/api/v1/incidents/%d/runbooks/%s/plan" % (incident_id, runbook),
        expected=(201,),
    )
    try:
        run_id = int(plan["id"])
    except (KeyError, TypeError, ValueError):
        raise SeedFailure("生成计划响应缺少 id：%s" % short(plan, 160))
    return run_id, plan


def four_eyes_and_execute(
    oncall: Api,
    approver1: Api,
    approver2: Api,
    run_id: int,
    *,
    request_note: str,
    approve_note_1: str,
    approve_note_2: str,
    execute_note: str,
) -> None:
    """提交审批 -> 两名审批人各投一票 -> 请求执行；全部断言 HTTP 成功。"""
    oncall.post_json("/api/v1/runbook-runs/%d/request-approval" % run_id, {"note": request_note})
    approver1.post_json("/api/v1/runbook-runs/%d/approve" % run_id, {"note": approve_note_1})
    approver2.post_json("/api/v1/runbook-runs/%d/approve" % run_id, {"note": approve_note_2})
    oncall.post_json("/api/v1/runbook-runs/%d/execute" % run_id, {"note": execute_note})


def wait_run(api: Api, run_id: int, *, timeout: float, label: str, expected: Sequence[str]) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_status: Optional[str] = None
    while True:
        run = api.get_json("/api/v1/runbook-runs/%d" % run_id)
        status = str(run.get("status") or "")
        if status != last_status:
            print("    [%s] run #%d 状态：%s" % (label, run_id, status), flush=True)
            last_status = status
        if status in TERMINAL_RUN_STATUSES:
            if status not in expected:
                extra = ""
                if run.get("rollback_reason"):
                    extra += "；rollback_reason=" + short(run.get("rollback_reason"), 160)
                if run.get("execution_error"):
                    extra += "；execution_error=" + short(run.get("execution_error"), 160)
                raise SeedFailure(
                    "[%s] run #%d 终态为 %s，期望 %s%s" % (label, run_id, status, "/".join(expected), extra)
                )
            return run
        if time.monotonic() > deadline:
            raise SeedFailure("[%s] 等待 run #%d 终态超时（%ss，当前 %s）" % (label, run_id, int(timeout), status))
        time.sleep(1.5)


def set_release_checked(k: Kubectl, release: str, latency_ms: int, query_base: str) -> None:
    k.set_release(release, latency_ms)
    wait_for("行情服务就绪（%s）" % release, lambda: health_version(query_base) == release, timeout=60.0, interval=1.0)


# --------------------------------------------------------------------------- seed steps A / B / C


def check_alert_recovery_keeps_acknowledged(incident: Dict[str, Any]) -> None:
    """A 步已确认接手；告警恢复只应更新告警与时间线，不应自动关单或改状态。"""
    status = incident.get("status")
    if status != "acknowledged":
        raise SeedFailure("[A] 告警恢复不应自动关单：事故应保持 acknowledged，实际 %s" % status)


def seed_a(
    *,
    stamp: str,
    args: argparse.Namespace,
    token: str,
    oncall: Api,
    approver1: Api,
    approver2: Api,
    k: Kubectl,
) -> Dict[str, Any]:
    """A：已恢复事故（回滚成功 + 告警恢复 + resolve + 复盘全填 + ZIP 证据包）。"""
    release_a = "v2-bad-demo-" + stamp
    run_suffix = "demo-" + stamp + "-a"
    started = iso(utcnow())
    print("\n[A] 已恢复事故：v2-bad 注入 -> 告警建单 -> ack -> 回滚成功 -> 告警恢复 -> resolve -> 复盘完成 -> 导出 ZIP", flush=True)
    set_release_checked(k, release_a, 1500, args.query_base)
    print("    已切到 %s（1500ms 延迟）" % release_a, flush=True)

    firing = webhook_payload(
        alertname="HighLatency",
        severity="critical",
        run=run_suffix,
        fingerprint=run_suffix,
        release=release_a,
        summary="行情查询接口 P99 延迟超过 800ms",
        description="演示基线 A：新版本 %s 注入 1500ms 延迟，/quote P99 持续超过 800ms 阈值。" % release_a,
        starts_at=started,
    )
    created = send_webhook(oncall, token, firing)
    if created.get("duplicate") is not False or not created.get("incident_id"):
        raise SeedFailure("[A] 告警建单异常：%s" % short(created, 200))
    incident_id = int(created["incident_id"])
    print("    事故已建档：%s（id=%d）" % (created.get("incident_no"), incident_id), flush=True)

    oncall.post_json(
        "/api/v1/incidents/%d/acknowledge" % incident_id,
        {"note": "值班员已确认，准备回滚到上一稳定版本。"},
    )

    run_id, _ = create_plan(oncall, incident_id, "rollback-market-query")
    four_eyes_and_execute(
        oncall, approver1, approver2, run_id,
        request_note="提交四眼审批：回滚行情查询服务到上一稳定版本 v1-good。",
        approve_note_1="已核对回滚步骤与影响范围，同意回滚。",
        approve_note_2="同意回滚；验证 /quote 延迟恢复后确认告警恢复。",
        execute_note="按批准计划发起执行：回滚 v2-bad 到 v1-good。",
    )
    run = wait_run(oncall, run_id, timeout=args.run_timeout, label="A/rollback", expected=("succeeded",))
    if run.get("verification_passed") is not True:
        raise SeedFailure("[A] 回滚 run 状态为 succeeded 但 verification_passed 不为 True")

    resolved_at = iso(utcnow())
    resolved = webhook_payload(
        alertname="HighLatency",
        severity="critical",
        run=run_suffix,
        fingerprint=run_suffix,
        release=release_a,
        summary="行情查询接口 P99 延迟超过 800ms",
        description="演示基线 A：新版本 %s 注入 1500ms 延迟，/quote P99 持续超过 800ms 阈值。" % release_a,
        starts_at=started,
        status="resolved",
        ends_at=resolved_at,
    )
    recovered = send_webhook(oncall, token, resolved)
    if int(recovered.get("alerts_resolved") or 0) < 1:
        raise SeedFailure("[A] 告警恢复 webhook 未被记录：%s" % short(recovered, 200))
    before_resolve = oncall.get_json("/api/v1/incidents/%d" % incident_id)
    check_alert_recovery_keeps_acknowledged(before_resolve)
    print("    告警已恢复（alerts_resolved=%s），事故保持 acknowledged（未自动关单）" % recovered.get("alerts_resolved"), flush=True)

    oncall.post_json(
        "/api/v1/incidents/%d/resolve" % incident_id,
        {"note": "回滚完成，/quote 延迟已恢复，告警已恢复，事故闭环。"},
    )

    postmortem = {
        "impact_note": "演示基线 A：行情查询接口 /quote P99 延迟在 800ms 阈值上方持续约 15 秒，触发 HighLatency 告警；期间 /quote 请求成功但耗时明显上升，未出现错误响应；仅影响演示行情入口（k3s NodePort 30080），无客户数据与持久化数据变更。",
        "root_cause": "演示服务 market-query-svc 新版本 v2-bad-demo 将默认延迟注入为 1500ms，叠加合成行情查询耗时后超过 P99 告警阈值；发布前未在预发环境执行延迟基线检查。",
        "response_review": "Alertmanager 告警自动建档后，值班员确认接手；按 rollback-market-query 预案完成 dry-run 与双人四眼审批后由执行器回滚 K8s Deployment 并验证 /healthz 与 /quote；验证通过后告警恢复，值班员确认闭环。全过程写入审计链，证据包可复核。",
        "action_items": "1) 发布流水线增加 P99 延迟基线门禁；2) 新版本发布后自动执行 60 秒金丝雀观察；3) 将延迟注入开关纳入变更审批清单。",
        "owner": "oncall",
    }
    saved = oncall.put_json("/api/v1/incidents/%d/postmortem" % incident_id, postmortem)
    if saved.get("missing_fields"):
        raise SeedFailure("[A] 复盘保存后仍有缺项：%s" % saved.get("missing_fields"))

    _, headers, zip_bytes = oncall.get_bytes("/api/v1/incidents/%d/evidence?format=zip" % incident_id)
    if len(zip_bytes) < 1000 or not zip_bytes.startswith(b"PK"):
        raise SeedFailure("[A] ZIP 证据包导出异常（%d 字节）" % len(zip_bytes))
    print("    复盘已完成（5 字段）；ZIP 证据包已导出（%d 字节）" % len(zip_bytes), flush=True)
    return {
        "incident_id": incident_id,
        "incident_no": created.get("incident_no"),
        "run_id": run_id,
        "run_no": run.get("run_no"),
        "run_status": run.get("status"),
        "export": "ZIP %d 字节" % len(zip_bytes),
    }


def seed_b(
    *,
    stamp: str,
    token: str,
    oncall: Api,
) -> Dict[str, Any]:
    """B：待处置事故（不 ack；维护页计划停在待审批 0/2，供审批队列/控制台横幅展示）。"""
    run_suffix = "demo-" + stamp + "-b"
    started = iso(utcnow())
    print("\n[B] 待处置事故：ErrorRateHigh(warning) 建单、暂不确认；生成维护页计划并提交审批（停在 0/2 待审批）", flush=True)
    firing = webhook_payload(
        alertname="ErrorRateHigh",
        severity="warning",
        run=run_suffix,
        fingerprint=run_suffix,
        release="v1-good",
        summary="行情查询接口 5xx 比例超过 1%",
        description="演示基线 B：待处置告警，值班员尚未确认；已生成 Nginx 维护页计划，等待两名审批人投票。",
        starts_at=started,
    )
    created = send_webhook(oncall, token, firing)
    if created.get("duplicate") is not False or not created.get("incident_id"):
        raise SeedFailure("[B] 告警建单异常：%s" % short(created, 200))
    incident_id = int(created["incident_id"])
    print("    事故已建档：%s（id=%d，保持待处置）" % (created.get("incident_no"), incident_id), flush=True)

    run_id, _ = create_plan(oncall, incident_id, "open-maintenance-page")
    oncall.post_json(
        "/api/v1/runbook-runs/%d/request-approval" % run_id,
        {"note": "提交四眼审批：为行情服务打开 Nginx 维护页（等待审批人投票，暂不执行）。"},
    )
    run = oncall.get_json("/api/v1/runbook-runs/%d" % run_id)
    if run.get("status") != "pending_approval":
        raise SeedFailure("[B] 维护页计划应停在 pending_approval，实际 %s" % run.get("status"))
    incident = oncall.get_json("/api/v1/incidents/%d" % incident_id)
    if incident.get("status") != "open":
        raise SeedFailure("[B] 事故状态应为 open，实际 %s" % incident.get("status"))
    print("    维护页计划 %s 已提交，停在 0/2 待审批（审批队列可见 1 张待审批卡片）" % run.get("run_no"), flush=True)
    return {
        "incident_id": incident_id,
        "incident_no": created.get("incident_no"),
        "run_id": run_id,
        "run_no": run.get("run_no"),
        "run_status": run.get("status"),
    }


def seed_c(
    *,
    stamp: str,
    args: argparse.Namespace,
    token: str,
    oncall: Api,
    approver1: Api,
    approver2: Api,
    k: Kubectl,
) -> Dict[str, Any]:
    """C：处理中事故（回滚到仍故障版本 -> 验证失败自动回滚开维护页 -> 恢复并关闭维护页 -> 部分复盘 -> JSON 导出）。"""
    release_c3 = "v3-bad-demo-" + stamp
    release_c4 = "v4-bad-demo-" + stamp
    run_suffix = "demo-" + stamp + "-c"
    started = iso(utcnow())
    print("\n[C] 处理中事故：v3-bad / v4-bad 故障演练 -> 回滚到上一版本仍超阈值 -> 验证失败自动开维护页 -> 恢复并关闭维护页 -> 部分复盘 + JSON 导出", flush=True)
    set_release_checked(k, release_c3, 1500, args.query_base)
    print("    已切到 %s（1500ms 延迟）" % release_c3, flush=True)
    set_release_checked(k, release_c4, 1500, args.query_base)
    print("    已切到 %s（1500ms 延迟；上一版本 = %s，回滚后仍会超阈值）" % (release_c4, release_c3), flush=True)

    firing = webhook_payload(
        alertname="HighLatency",
        severity="critical",
        run=run_suffix,
        fingerprint=run_suffix,
        release=release_c4,
        summary="行情查询接口 P99 延迟超过 800ms",
        description="演示基线 C：新版本 %s 注入 1500ms 延迟，回滚到上一版本 %s 仍超阈值，验证失败将自动打开维护页。" % (release_c4, release_c3),
        starts_at=started,
    )
    created = send_webhook(oncall, token, firing)
    if created.get("duplicate") is not False or not created.get("incident_id"):
        raise SeedFailure("[C] 告警建单异常：%s" % short(created, 200))
    incident_id = int(created["incident_id"])
    print("    事故已建档：%s（id=%d）" % (created.get("incident_no"), incident_id), flush=True)

    oncall.post_json(
        "/api/v1/incidents/%d/acknowledge" % incident_id,
        {"note": "值班员已确认；先回滚到上一版本，若验证仍失败将自动打开维护页。"},
    )

    run_id, _ = create_plan(oncall, incident_id, "rollback-market-query")
    four_eyes_and_execute(
        oncall, approver1, approver2, run_id,
        request_note="提交四眼审批：回滚行情查询服务到上一版本（故障演练，验证自动止损）。",
        approve_note_1="已核对故障演练步骤与回滚范围，同意执行。",
        approve_note_2="同意执行；如验证失败，自动打开维护页止损。",
        execute_note="按批准计划发起执行：故障演练，验证失败时自动回滚并打开维护页。",
    )
    run = wait_run(oncall, run_id, timeout=args.run_timeout, label="C/rollback", expected=("rolled_back",))
    if run.get("verification_passed") is not False:
        raise SeedFailure("[C] rolled_back run 的 verification_passed 应为 False")
    print("    验证失败已自动回滚止损：%s" % short(run.get("rollback_reason"), 160), flush=True)

    # 止损后入口应为 503 维护页；恢复 Deployment 到 v1-good，再走 close-maintenance-page 关闭维护页。
    status_503, _, _ = entry_info(args.entry_base)
    if status_503 != 503:
        raise SeedFailure("[C] 自动回滚后入口应为 503 维护页，实际 HTTP %s" % status_503)
    print("    维护页已生效：入口 HTTP 503；恢复 Deployment 为 v1-good 并关闭维护页", flush=True)
    k.run("-n", args.namespace, "apply", "-f", "deploy/k8s/30-market-query-svc.yaml")
    k.run("-n", args.namespace, "rollout", "status", "deployment/" + DEPLOYMENT, "--timeout=120s")
    wait_for("行情服务就绪（v1-good）", lambda: health_version(args.query_base) == "v1-good", timeout=60.0, interval=1.0)

    close_run_id, _ = create_plan(oncall, incident_id, "close-maintenance-page")
    four_eyes_and_execute(
        oncall, approver1, approver2, close_run_id,
        request_note="提交四眼审批：关闭维护页，恢复行情查询入口。",
        approve_note_1="已确认后端已恢复 v1-good，同意关闭维护页。",
        approve_note_2="同意关闭维护页并复核入口与延迟。",
        execute_note="按批准计划发起执行：关闭维护页并复核入口 200。",
    )
    close_run = wait_run(oncall, close_run_id, timeout=args.run_timeout, label="C/close", expected=("succeeded",))
    if close_run.get("verification_passed") is not True:
        raise SeedFailure("[C] 关闭维护页 run 状态 succeeded 但 verification_passed 不为 True")
    wait_for(
        "入口恢复 200 且版本为 v1-good",
        lambda: entry_ready(args.entry_base, "v1-good"),
        timeout=60.0,
        interval=2.0,
    )
    print("    维护页已关闭，入口恢复 HTTP 200（v1-good）", flush=True)

    partial = {
        "impact_note": "演示基线 C：故障演练 v3-bad 与 v4-bad 两个版本连续发布，/quote 响应耗时升至 1503ms，超过 800ms 阈值；验证失败后执行器自动回滚并打开 Nginx 维护页止损，演练结束已恢复 v1-good 并关闭维护页。",
        "root_cause": "v3-bad / v4-bad 版本均保留 1500ms 延迟注入；回滚到上一版本后 /quote 仍超过 800ms 阈值，自动止损逻辑按预期打开维护页；恢复 v1-good 后延迟恢复正常。",
    }
    saved = oncall.put_json("/api/v1/incidents/%d/postmortem" % incident_id, partial)
    missing = saved.get("missing_fields") or []
    if missing != ["response_review", "action_items", "owner"]:
        raise SeedFailure("[C] 部分复盘的缺项应为基础 3 项，实际 %s" % missing)

    evidence = oncall.get_json("/api/v1/incidents/%d/evidence?format=json" % incident_id, timeout=90.0)
    if not evidence.get("export_no") or evidence.get("file_count") != 7:
        raise SeedFailure("[C] JSON 证据包异常：export_no=%s file_count=%s" % (evidence.get("export_no"), evidence.get("file_count")))
    if (evidence.get("audit") or {}).get("valid") is not True:
        raise SeedFailure("[C] 导出时整链校验未通过：%s" % short(evidence.get("audit"), 200))
    print("    部分复盘已保存（待补充 3 项：处置复盘 / 改进项 / 复盘负责人）；JSON 证据包 %s 已导出" % evidence.get("export_no"), flush=True)
    return {
        "incident_id": incident_id,
        "incident_no": created.get("incident_no"),
        "run_id": run_id,
        "run_no": run.get("run_no"),
        "run_status": run.get("status"),
        "close_run_id": close_run_id,
        "close_run_no": close_run.get("run_no"),
        "close_run_status": close_run.get("status"),
        "export": "JSON %s" % evidence.get("export_no"),
    }


# --------------------------------------------------------------------------- cleanup and final verification


def cleanup(
    *,
    args: argparse.Namespace,
    k: Kubectl,
    admin: Optional[Api],
    state: Dict[str, Any],
) -> List[str]:
    """无论成功失败都执行：恢复 k8s 基线、清临时冻结覆盖、处理静默。返回错误列表（不抛异常）。"""
    errors: List[str] = []
    print("\n[清理] 恢复 k8s 基线（v1-good + 维护页 normal）、清除临时冻结覆盖、处理临时静默…", flush=True)

    try:
        k.apply_baseline(args.namespace)
        wait_for("行情服务就绪（v1-good）", lambda: health_version(args.query_base) == "v1-good", timeout=60.0, interval=1.0)
        wait_for("入口恢复 200", lambda: entry_info(args.entry_base)[0] == 200, timeout=60.0, interval=2.0)
        print("    基线已恢复：k3s market-query-svc=v1-good，入口 HTTP 200。", flush=True)
    except Exception as exc:  # noqa: BLE001 - 清理阶段尽量继续做其他项
        errors.append("恢复基线失败：" + str(exc))
        print("    [警告] 恢复基线失败：%s" % short(exc, 240), flush=True)

    if state.get("override_set"):
        if admin is None:
            errors.append("临时冻结覆盖未清除（缺少管理员会话），请手动 DELETE /api/v1/config/change-window/override")
        else:
            try:
                admin.delete_json("/api/v1/config/change-window/override")
                state["override_set"] = False
                print("    临时冻结覆盖已清除，恢复交易时段自动冻结。", flush=True)
            except Exception as exc:  # noqa: BLE001
                errors.append("清除临时冻结覆盖失败：" + str(exc))
                print("    [警告] 清除临时冻结覆盖失败：%s" % short(exc, 240), flush=True)
    else:
        print("    未设置过临时冻结覆盖，无需清除。", flush=True)

    silence_id = state.get("silence_id")
    if silence_id:
        releases = set(state.get("releases") or [])
        cleared = _wait_no_active_alerts(args.prometheus_url, releases, timeout=args.alert_timeout)
        if cleared:
            if delete_silence(args.alertmanager_url, silence_id):
                state["silence_id"] = None
                print("    本批 release 无活动告警，临时静默已删除。", flush=True)
            else:
                errors.append("删除临时静默失败（将在 %ss 内自动过期）：%s" % (args.silence_seconds, silence_id))
                print("    [警告] 删除临时静默失败（将自动过期）：%s" % silence_id, flush=True)
        else:
            errors.append(
                "Prometheus 中仍有本批 release 的活动告警或查询失败；静默保留至自动过期（%ss，id=%s）"
                % (args.silence_seconds, silence_id)
            )
            print(
                "    [警告] 仍有本批 release 的活动告警（或 Prometheus 查询失败）；静默保留至约 %ss 后自动过期：%s"
                % (args.silence_seconds, silence_id),
                flush=True,
            )
    else:
        print("    未创建临时静默（--skip-silence 或创建失败）。", flush=True)
    return errors


def _wait_no_active_alerts(prom_url: str, releases: Sequence[str], *, timeout: float) -> bool:
    """轮询 Prometheus 直到本批 release 无 firing/pending 告警；查询失败或超时返回 False。"""
    deadline = time.monotonic() + timeout
    checked = 0
    while True:
        alerts = prom_active_alerts(prom_url)
        if alerts is None:
            print("    [警告] 无法查询 Prometheus 告警（%s）；为避免真实告警，静默保留至过期。" % prom_url, flush=True)
            return False
        active = [
            a for a in alerts
            if str((a.get("labels") or {}).get("release") or "") in releases
        ]
        checked += 1
        if not active:
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(3.0)


def final_verify(
    *,
    args: argparse.Namespace,
    oncall: Api,
    res_a: Dict[str, Any],
    res_b: Dict[str, Any],
    res_c: Dict[str, Any],
) -> Dict[str, Any]:
    """清理完成后核对演示终态：事故 3 条与状态、审批队列 1 张待审批、审计链 valid、入口/健康。"""
    print("\n[核对] 演示终态…", flush=True)
    incidents = oncall.get_json("/api/v1/incidents")
    if not isinstance(incidents, list) or len(incidents) != 3:
        raise SeedFailure("核对失败：事故数应为 3，实际 %s" % (len(incidents) if isinstance(incidents, list) else incidents))
    by_id = {int(item["id"]): item for item in incidents}
    expected_status = {
        res_a["incident_id"]: "resolved",
        res_b["incident_id"]: "open",
        res_c["incident_id"]: "acknowledged",
    }
    for incident_id, status in expected_status.items():
        actual = (by_id.get(incident_id) or {}).get("status")
        if actual != status:
            raise SeedFailure("核对失败：事故 #%d 状态应为 %s，实际 %s" % (incident_id, status, actual))

    run_b = oncall.get_json("/api/v1/runbook-runs/%d" % res_b["run_id"])
    if run_b.get("status") != "pending_approval":
        raise SeedFailure("核对失败：B 的计划应停在 pending_approval，实际 %s" % run_b.get("status"))
    run_a = oncall.get_json("/api/v1/runbook-runs/%d" % res_a["run_id"])
    if run_a.get("status") != "succeeded":
        raise SeedFailure("核对失败：A 的回滚 run 应为 succeeded，实际 %s" % run_a.get("status"))
    run_c = oncall.get_json("/api/v1/runbook-runs/%d" % res_c["run_id"])
    if run_c.get("status") != "rolled_back":
        raise SeedFailure("核对失败：C 的回滚 run 应为 rolled_back，实际 %s" % run_c.get("status"))
    close_c = oncall.get_json("/api/v1/runbook-runs/%d" % res_c["close_run_id"])
    if close_c.get("status") != "succeeded":
        raise SeedFailure("核对失败：C 的关闭维护页 run 应为 succeeded，实际 %s" % close_c.get("status"))

    entry_status, content_type, payload = entry_info(args.entry_base)
    if entry_status != 200 or "application/json" not in content_type.lower():
        raise SeedFailure("核对失败：行情入口应 200 JSON，实际 HTTP %s / %s" % (entry_status, content_type))
    if b"\"version\":\"v1-good\"" not in payload.replace(b" ", b""):
        raise SeedFailure("核对失败：行情入口版本应为 v1-good：%s" % short(payload, 160))
    qversion = health_version(args.query_base)
    if qversion != "v1-good":
        raise SeedFailure("核对失败：行情服务版本应为 v1-good，实际 %s" % qversion)

    audit = oncall.get_json("/api/v1/audit/verify")
    if audit.get("valid") is not True:
        raise SeedFailure("核对失败：审计链校验未通过：%s" % short(audit, 200))

    stats = {
        "incidents": len(incidents),
        "open": sum(1 for item in incidents if item.get("status") == "open"),
        "acknowledged": sum(1 for item in incidents if item.get("status") == "acknowledged"),
        "resolved": sum(1 for item in incidents if item.get("status") == "resolved"),
        "pending_approvals": 1,
        "audit_entries": audit.get("entries"),
        "entry_status": entry_status,
        "query_version": qversion,
    }
    print(
        "    事故 %d 条（待处置 %d / 处理中 %d / 已恢复 %d）；待审批计划 1 张；审计链 valid（%s 条）；"
        "入口 %s（%s）；行情服务 %s"
        % (
            stats["incidents"], stats["open"], stats["acknowledged"], stats["resolved"],
            stats["audit_entries"], stats["entry_status"], content_type.split(";")[0], stats["query_version"],
        ),
        flush=True,
    )
    return stats


# --------------------------------------------------------------------------- orchestration


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="DutyFlow M6 演示基线造数：重建 3 个事故（已恢复 / 待处置 / 处理中）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印将要执行的步骤，不登录、不改数据")
    parser.add_argument("--skip-silence", action="store_true", help="不创建/删除 Alertmanager 临时静默")
    parser.add_argument("--base-url", default=DEFAULT_BASE, help="DutyFlow 控制台/API 地址（默认 %s）" % DEFAULT_BASE)
    parser.add_argument("--query-base", default=DEFAULT_QUERY_BASE, help="行情服务 /healthz 地址（默认 %s）" % DEFAULT_QUERY_BASE)
    parser.add_argument("--entry-base", default=DEFAULT_ENTRY_BASE, help="行情入口地址（默认 %s）" % DEFAULT_ENTRY_BASE)
    parser.add_argument("--prometheus-url", default=DEFAULT_PROM, help="Prometheus 地址（默认 %s）" % DEFAULT_PROM)
    parser.add_argument("--alertmanager-url", default=DEFAULT_AM, help="Alertmanager 地址（默认 %s）" % DEFAULT_AM)
    parser.add_argument("--kubectl", default="kubectl", help="kubectl 可执行文件（默认 kubectl；自动加入 /usr/local/bin PATH）")
    parser.add_argument("--namespace", default=NAMESPACE, help="k3s 命名空间（默认 %s）" % NAMESPACE)
    parser.add_argument("--demo-users", default=str(DEFAULT_DEMO_USERS), help="演示账号文件（默认 deploy/demo_users.txt）")
    parser.add_argument("--env-file", default=str(DEFAULT_ENV_FILE), help=".env 路径（读取 WEBHOOK_TOKEN / ADMIN_USERNAME）")
    parser.add_argument("--webhook-token", default="", help="覆盖 .env 中的 WEBHOOK_TOKEN")
    parser.add_argument("--admin-username", default="", help="管理员账号（默认 .env ADMIN_USERNAME 或 opsadmin）")
    parser.add_argument("--silence-seconds", type=int, default=360, help="临时静默时长（默认 360 秒）")
    parser.add_argument("--alert-timeout", type=int, default=90, help="清理时等待本批真实告警消失的上限（默认 90 秒）")
    parser.add_argument("--run-timeout", type=int, default=120, help="等待 run 进入终态的上限（默认 120 秒）")
    return parser


def print_plan(args: argparse.Namespace, stamp: str, users: Dict[str, str], token: str) -> None:
    rel_a = "v2-bad-demo-" + stamp
    rel_c3 = "v3-bad-demo-" + stamp
    rel_c4 = "v4-bad-demo-" + stamp
    print("DutyFlow M6 演示基线造数（dry-run，不登录、不改任何数据）")
    print("  stamp=%s；预计 1.5–2.5 分钟；目标：%s" % (stamp, args.base_url))
    print("  k3s：namespace=%s，deployment=%s；入口=%s；行情健康=%s" % (args.namespace, DEPLOYMENT, args.entry_base, args.query_base))
    print("  预检：kubectl apply -f deploy/k8s 恢复基线 v1-good / 维护页 normal；库里需 0 事故")
    print("  冻结：若交易时段冻结，则管理员临时 force_open 覆盖；结束/失败时清除")
    if args.skip_silence:
        print("  静默：跳过（--skip-silence）")
    else:
        print("  静默：Alertmanager 创建 6 分钟静默（HighLatency|ErrorRateHigh）；结束前轮询 Prometheus 后删除")
    print("  A 已恢复：set env %s/1500ms -> 合成 HighLatency(critical) 建单 -> ack -> rollback 双人审批执行(succeeded) ->" % rel_a)
    print("             同 groupKey 的 resolved webhook -> resolve -> 复盘 5 字段 -> 导出 ZIP")
    print("  B 待处置：合成 ErrorRateHigh(warning) 建单（不 ack）-> open-maintenance-page 计划 -> 提交审批停在 0/2")
    print("  C 处理中：set env %s/1500ms -> set env %s/1500ms -> 合成 HighLatency 建单 -> ack ->" % (rel_c3, rel_c4))
    print("             rollback（回滚到 %s 仍超阈值）-> 验证失败自动开维护页（rolled_back, 入口 503）->" % rel_c3)
    print("             恢复 Deployment v1-good -> close-maintenance-page 执行(succeeded, 入口 200) -> 部分复盘 -> 导出 JSON")
    print("  清理：kubectl apply 基线、清临时冻结覆盖、删除静默；核对 事故 3 / 待审批 1 / 审计链 valid")
    print("  协议：4 个账号登录；管理员密码交互输入或环境变量 DUTYFLOW_ADMIN_PASSWORD；webhook Token %s" % ("已从 env/参数读取" if token else "未读取到（真实运行前需 .env WEBHOOK_TOKEN 或 --webhook-token）"))
    print("  演示账号：%s（密码读 %s，不在此展示）" % (", ".join(sorted(users)) if users else "未读取到（真实运行前需先执行 scripts/m3_prepare.sh 或 seed_users.py --demo）", args.demo_users))


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - 老终端不支持时忽略
            pass

    stamp = datetime.now(timezone.utc).strftime("%y%m%d%H%M%S")
    env_values = load_env_file(Path(args.env_file))
    token = (args.webhook_token or env_values.get("WEBHOOK_TOKEN") or os.environ.get("DUTYFLOW_WEBHOOK_TOKEN") or "").strip()
    demo_users_path = Path(args.demo_users)
    users = read_demo_users(demo_users_path)
    admin_username = (args.admin_username or env_values.get("ADMIN_USERNAME") or os.environ.get("DUTYFLOW_ADMIN_USERNAME") or "opsadmin").strip()
    state: Dict[str, Any] = {"override_set": False, "silence_id": None, "releases": []}

    if args.dry_run:
        print_plan(args, stamp, users, token)
        return 0

    # ---- 真实运行前的前置检查（不产生业务写入）
    if not token:
        print("[demo_seed] 缺少 WEBHOOK_TOKEN：请在 .env 中配置，或传 --webhook-token。", file=sys.stderr)
        return 1
    if not users:
        print(
            "[demo_seed] 未读取到演示账号：请确认 %s 存在（可先执行 bash scripts/m3_prepare.sh 或 docker compose exec app python scripts/seed_users.py --demo）。"
            % demo_users_path,
            file=sys.stderr,
        )
        return 1
    for name in ("oncall", "approver1", "approver2"):
        if name not in users:
            print("[demo_seed] %s 中缺少演示账号 %s。" % (demo_users_path, name), file=sys.stderr)
            return 1
    if shutil.which(args.kubectl, path="/usr/local/bin:/usr/local/sbin:" + os.environ.get("PATH", "")) is None:
        print("[demo_seed] 未找到 kubectl（%s）；请确认 k3s 已安装，或传 --kubectl 指定路径。" % args.kubectl, file=sys.stderr)
        return 1

    admin_password = os.environ.get("DUTYFLOW_ADMIN_PASSWORD", "")
    if not admin_password:
        try:
            admin_password = getpass.getpass("输入 DutyFlow 管理员 %s 的密码（不回显）：" % admin_username)
        except (EOFError, KeyboardInterrupt):
            print("\n[demo_seed] 已取消（未读取到管理员密码）。", file=sys.stderr)
            return 1
    if not admin_password:
        print("[demo_seed] 管理员密码为空，已取消。", file=sys.stderr)
        return 1

    print("DutyFlow M6 演示基线造数 -> %s（stamp=%s，k8s=%s）" % (args.base_url, stamp, args.namespace), flush=True)
    k = Kubectl(args.kubectl)
    oncall = Api(args.base_url, "oncall")
    approver1 = Api(args.base_url, "approver1")
    approver2 = Api(args.base_url, "approver2")
    admin = Api(args.base_url, "admin")
    failed: Optional[str] = None
    res_a: Dict[str, Any] = {}
    res_b: Dict[str, Any] = {}
    res_c: Dict[str, Any] = {}
    cleanup_errors: List[str] = []

    try:
        # 1) 登录 4 个账号；先核对演示库为空（避免在真实台账上叠加演示数据）。
        admin.login(admin_username, admin_password)
        oncall.login("oncall", users["oncall"])
        approver1.login("approver1", users["approver1"])
        approver2.login("approver2", users["approver2"])
        print("    4 个账号已登录（admin / oncall / approver1 / approver2）", flush=True)
        existing = oncall.get_json("/api/v1/incidents")
        if existing:
            raise SeedFailure(
                "演示库不是空的（已有 %d 条事故）；请先执行 bash scripts/demo_reset.sh --yes 清空后再造数。" % len(existing)
            )

        # 2) 恢复 k8s 基线（v1-good + 维护页 normal），确保「rollback 到上一版本」回到 v1-good。
        print("\n[预检] 恢复 k8s 基线（v1-good / 维护页 normal）…", flush=True)
        k.apply_baseline(args.namespace)
        wait_for("行情服务就绪（v1-good）", lambda: health_version(args.query_base) == "v1-good", timeout=60.0, interval=1.0)
        wait_for("入口 HTTP 200", lambda: entry_info(args.entry_base)[0] == 200, timeout=60.0, interval=2.0)
        print("    基线就绪：market-query-svc=v1-good，入口 200。", flush=True)

        # 3) 交易时段冻结：临时 force_open（结束时无条件清除），否则破坏性预案无法提交/执行。
        window = admin.get_json("/api/v1/config/change-window")
        if window.get("frozen"):
            admin.put_json(
                "/api/v1/config/change-window/override",
                {"mode": "force_open", "note": "演示造数临时解除冻结（脚本自动清理）"},
            )
            state["override_set"] = True
            print("    当前为冻结窗口（%s）；已临时覆盖为可执行，结束/失败时自动清除。" % (window.get("reason_code") or window.get("override_mode_label") or "frozen"), flush=True)
        else:
            print("    当前非冻结窗口（%s），无需临时覆盖。" % (window.get("reason_code") or "off_hours"), flush=True)

        # 4) 临时静默（真实告警多建事故的防线）；失败只告警不阻断。
        if not args.skip_silence:
            silence_id = create_silence(args.alertmanager_url, args.silence_seconds)
            if silence_id:
                state["silence_id"] = silence_id
                print("    已创建临时静默（%ss）：%s" % (args.silence_seconds, silence_id), flush=True)
            else:
                print("    [警告] 未能创建 Alertmanager 临时静默（%s）；继续造数，但真实告警可能多建事故。" % args.alertmanager_url, flush=True)
        else:
            print("    按 --skip-silence 跳过临时静默。", flush=True)

        state["releases"] = ["v2-bad-demo-" + stamp, "v3-bad-demo-" + stamp, "v4-bad-demo-" + stamp]

        # 5) A -> B -> C。
        res_a = seed_a(stamp=stamp, args=args, token=token, oncall=oncall, approver1=approver1, approver2=approver2, k=k)
        res_b = seed_b(stamp=stamp, token=token, oncall=oncall)
        res_c = seed_c(stamp=stamp, args=args, token=token, oncall=oncall, approver1=approver1, approver2=approver2, k=k)
    except (SeedFailure, ApiError) as exc:
        failed = str(exc)
        print("\n[demo_seed] FAILED：" + failed, file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        failed = "用户中断（Ctrl+C）"
        print("\n[demo_seed] 已中断（Ctrl+C）。", file=sys.stderr, flush=True)
    finally:
        cleanup_errors = cleanup(args=args, k=k, admin=admin if (admin.cookie) else None, state=state)

    if failed is not None:
        print("\n[demo_seed] 造数未完成：" + failed, file=sys.stderr)
        if cleanup_errors:
            for item in cleanup_errors:
                print("[demo_seed] 清理警告：" + item, file=sys.stderr)
        print("[demo_seed] 已尽力恢复基线；修复后请先执行 bash scripts/demo_reset.sh --yes 再重跑。", file=sys.stderr)
        return 1

    # 6) 清理完成后核对终态。
    stats: Dict[str, Any] = {}
    try:
        stats = final_verify(args=args, oncall=oncall, res_a=res_a, res_b=res_b, res_c=res_c)
    except (SeedFailure, ApiError) as exc:
        print("[demo_seed] 终态核对失败：" + str(exc), file=sys.stderr)
        return 1

    print("\n===== 演示基线已就绪 =====")
    print("A 已恢复  %s  incident#%d  run %s(%s)  %s" % (res_a.get("incident_no"), res_a["incident_id"], res_a.get("run_no"), res_a.get("run_status"), res_a.get("export")))
    print("B 待处置  %s  incident#%d  run %s(%s)  审批队列待审批 1 张" % (res_b.get("incident_no"), res_b["incident_id"], res_b.get("run_no"), res_b.get("run_status")))
    print("C 处理中  %s  incident#%d  run %s(%s) + close %s(%s)  %s" % (
        res_c.get("incident_no"), res_c["incident_id"], res_c.get("run_no"), res_c.get("run_status"),
        res_c.get("close_run_no"), res_c.get("close_run_status"), res_c.get("export"),
    ))
    print("控制台：%s/   账号：opsadmin / oncall / approver1 / approver2（密码见 %s，管理员密码为你的输入）" % (args.base_url.rstrip("/"), demo_users_path))
    print("市场入口：%s/（v1-good，HTTP 200）；审计链：valid（%s 条）；事故 %d（待处置 %d / 处理中 %d / 已恢复 %d）" % (
        args.entry_base.rstrip("/"), stats.get("audit_entries"), stats.get("incidents"),
        stats.get("open"), stats.get("acknowledged"), stats.get("resolved"),
    ))
    if cleanup_errors:
        for item in cleanup_errors:
            print("[demo_seed] 清理警告：" + item, file=sys.stderr)
    print("重置：bash scripts/demo_reset.sh --yes（清空+重造）；只清空：bash scripts/demo_reset.sh --yes --clean-only")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
