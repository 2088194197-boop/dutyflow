"""M6 演示造数端到端回归（内存假后端，不依赖 k3s/MySQL/Redis）。"""
from __future__ import annotations

import json
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts import demo_seed

USERS = {"oncall": "p1", "approver1": "p2", "approver2": "p3"}
ADMIN_PASSWORD = "adminpw"


class FakeWorld:
    """内存版 DutyFlow + k3s：只实现 demo_seed 用到的端点和状态机。"""

    def __init__(self):
        self.incidents = {}
        self.next_incident = 1
        self.runs = {}
        self.next_run = 1
        self.sessions = {}
        self.next_session = 1
        self.postmortems = {}
        self.exports = []
        self.release = "v1-good"
        self.maintenance = False
        self.override = None
        self.audit_entries = 30

    # ---- helpers
    def _json(self, payload, status=200):
        return status, {"Content-Type": "application/json"}, json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def _user(self, cookie):
        token = (cookie or "").split(";", 1)[0].strip()
        if token.startswith("dutyflow_session="):
            token = token.split("=", 1)[1]
        return self.sessions.get(token)

    def _incident(self, incident_id):
        incident = self.incidents.get(int(incident_id))
        if incident is None:
            return None, (404, {}, b'{"detail":"incident not found"}')
        return incident, None

    def _run(self, run_id):
        run = self.runs.get(int(run_id))
        if run is None:
            return None, (404, {}, b'{"detail":"run not found"}')
        return run, None

    # ---- HTTP
    def raw_request(self, method, url, *, body=None, form=None, headers=None, cookie=None, timeout=20.0, follow_redirects=True):
        method = method.upper()
        parts = urlsplit(url)
        path = parts.path
        headers = headers or {}
        auth = ""
        for key, value in headers.items():
            if key.lower() == "authorization":
                auth = value

        if path == "/login" and method == "POST":
            data = form or {}
            user, password = data.get("username"), data.get("password")
            valid = (user == "opsadmin" and password == ADMIN_PASSWORD) or USERS.get(user) == password
            if not valid:
                return 401, {}, b'{"detail":"bad credentials"}'
            sid = "sess-%d" % self.next_session
            self.next_session += 1
            self.sessions[sid] = user
            return 303, {"Location": "/", "Set-Cookie": "dutyflow_session=%s; Path=/; HttpOnly; SameSite=Lax" % sid}, b""

        if path == "/api/v1/webhooks/alertmanager" and method == "POST":
            if auth != "Bearer t":
                return 401, {}, b'{"detail":"invalid webhook token"}'
            payload = body or {}
            group = payload.get("groupKey", "")
            labels = payload.get("commonLabels") or {}
            status = payload.get("status")
            existing = next((inc for inc in self.incidents.values() if inc["_group"] == group), None)
            if existing is not None:
                if status == "resolved":
                    existing["alerts_resolved"] = int(existing.get("alerts_resolved") or 0) + 1
                    return self._json({"duplicate": True, "incident_id": existing["id"], "incident_no": existing["incident_no"], "alerts_resolved": 1, "alerts_firing": 0})
                return self._json({"duplicate": True, "incident_id": existing["id"], "incident_no": existing["incident_no"], "alerts_resolved": 0, "alerts_firing": 1})
            if status == "resolved":
                return self._json({"duplicate": False, "incident_id": None, "alerts_resolved": 0, "alerts_firing": 0})
            incident_id = self.next_incident
            self.next_incident += 1
            incident = {
                "id": incident_id,
                "incident_no": "INC-TEST-%04d" % incident_id,
                "title": "market-query-svc: %s" % (labels.get("alertname") or "alert"),
                "status": "open",
                "severity": labels.get("severity"),
                "release": labels.get("release"),
                "alerts_resolved": 0,
                "_group": group,
            }
            self.incidents[incident_id] = incident
            return self._json({"duplicate": False, "incident_id": incident_id, "incident_no": incident["incident_no"], "alerts_resolved": 0, "alerts_firing": 1})

        if path == "/api/v1/incidents" and method == "GET":
            items = [self._public_incident(inc) for inc in sorted(self.incidents.values(), key=lambda i: i["id"], reverse=True)]
            return self._json(items)

        match = re.match(r"^/api/v1/incidents/(\d+)$", path)
        if match:
            incident, error = self._incident(match.group(1))
            if error:
                return error
            return self._json(self._public_incident(incident))

        match = re.match(r"^/api/v1/incidents/(\d+)/(acknowledge|resolve)$", path)
        if match and method == "POST":
            incident, error = self._incident(match.group(1))
            if error:
                return error
            incident["status"] = "acknowledged" if match.group(2) == "acknowledge" else "resolved"
            return self._json(self._public_incident(incident))

        match = re.match(r"^/api/v1/incidents/(\d+)/runbooks/([a-z0-9-]+)/plan$", path)
        if match and method == "POST":
            incident, error = self._incident(match.group(1))
            if error:
                return error
            run_id = self.next_run
            self.next_run += 1
            run = {
                "id": run_id,
                "run_no": "RB-TEST-%04d" % run_id,
                "incident_id": incident["id"],
                "incident_no": incident["incident_no"],
                "runbook_name": match.group(2),
                "status": "planned",
                "requester": None,
                "votes": {},
                "verification_passed": None,
                "rollback_reason": None,
                "execution_error": None,
            }
            self.runs[run_id] = run
            return self._json(self._public_run(run), 201)

        match = re.match(r"^/api/v1/runbook-runs/(\d+)$", path)
        if match and method == "GET":
            run, error = self._run(match.group(1))
            if error:
                return error
            return self._json(self._public_run(run))

        match = re.match(r"^/api/v1/runbook-runs/(\d+)/request-approval$", path)
        if match and method == "POST":
            run, error = self._run(match.group(1))
            if error:
                return error
            run["requester"] = self._user(cookie)
            run["status"] = "pending_approval"
            return self._json(self._public_run(run))

        match = re.match(r"^/api/v1/runbook-runs/(\d+)/approve$", path)
        if match and method == "POST":
            run, error = self._run(match.group(1))
            if error:
                return error
            run["votes"][self._user(cookie)] = (body or {}).get("note", "")
            run["status"] = "approved" if len(run["votes"]) >= 2 else "pending_approval"
            return self._json(self._public_run(run))

        match = re.match(r"^/api/v1/runbook-runs/(\d+)/execute$", path)
        if match and method == "POST":
            run, error = self._run(match.group(1))
            if error:
                return error
            if run["status"] != "approved":
                return 409, {}, b'{"detail":"run is not approved"}'
            incident = self.incidents[run["incident_id"]]
            name = run["runbook_name"]
            if name == "close-maintenance-page":
                self.maintenance = False
                run["status"] = "succeeded"
                run["verification_passed"] = True
            elif name == "open-maintenance-page":
                self.maintenance = True
                run["status"] = "succeeded"
                run["verification_passed"] = True
            elif name == "rollback-market-query":
                if str(incident.get("release") or "").startswith("v2-bad-demo-"):
                    self.release = "v1-good"
                    run["status"] = "succeeded"
                    run["verification_passed"] = True
                else:
                    self.maintenance = True
                    run["status"] = "rolled_back"
                    run["verification_passed"] = False
                    run["rollback_reason"] = "响应耗时 1503ms 超过阈值 800ms（共尝试 3 次）"
            else:
                raise AssertionError("fake 未实现 runbook: %s" % name)
            return self._json(self._public_run(run))

        match = re.match(r"^/api/v1/incidents/(\d+)/postmortem$", path)
        if match and method == "PUT":
            incident, error = self._incident(match.group(1))
            if error:
                return error
            fields = ("impact_note", "root_cause", "response_review", "action_items", "owner")
            data = {key: ((body or {}).get(key) or "").strip() for key in fields}
            self.postmortems[incident["id"]] = data
            missing = [key for key in fields if not data[key]]
            return self._json({"incident_id": incident["id"], "postmortem": data, "missing_fields": missing, "missing_labels": missing})

        match = re.match(r"^/api/v1/incidents/(\d+)/evidence$", path)
        if match and method == "GET":
            incident, error = self._incident(match.group(1))
            if error:
                return error
            fmt = (parse_qs(parts.query).get("format") or ["json"])[0]
            export_no = "EV-TEST-%06d" % (len(self.exports) + 1)
            self.exports.append((incident["id"], fmt, export_no))
            if fmt == "zip":
                return 200, {"Content-Type": "application/zip"}, b"PK\x03\x04" + b"0" * 1500
            return self._json({"export_no": export_no, "incident_id": incident["id"], "file_count": 7, "audit": {"valid": True, "entries": self.audit_entries}})

        if path == "/api/v1/audit/verify" and method == "GET":
            return self._json({"valid": True, "entries": self.audit_entries, "broken_at": None})

        if path == "/api/v1/config/change-window" and method == "GET":
            frozen = self.override != "force_open"
            return self._json({"frozen": frozen, "reason_code": "trading_session" if frozen else "override_open", "override_mode": self.override})

        if path == "/api/v1/config/change-window/override" and method == "PUT":
            self.override = (body or {}).get("mode")
            return self._json({"frozen": False, "override_mode": self.override})

        if path == "/api/v1/config/change-window/override" and method == "DELETE":
            self.override = None
            return self._json({"frozen": True, "override_mode": None})

        raise AssertionError("fake 未实现路由：%s %s" % (method, path))

    def _public_incident(self, incident):
        return {key: value for key, value in incident.items() if not key.startswith("_")}

    def _public_run(self, run):
        return {key: value for key, value in run.items() if key != "votes"}

    # ---- plain HTTP (health/entry)
    def http_get(self, url, timeout=8.0):
        if url.rstrip("/").endswith("/healthz"):
            return 200, {"Content-Type": "application/json"}, json.dumps({"status": "ok", "version": self.release}).encode()
        if self.maintenance:
            return 503, {"Content-Type": "text/html; charset=utf-8"}, b"<html><body>503 maintenance</body></html>"
        return 200, {"Content-Type": "application/json"}, json.dumps({"service": "market-query-svc", "version": self.release, "description": "fake"}).encode()


class FakeKubectl:
    def __init__(self, world):
        self.world = world
        self.calls = []

    def run(self, *args, timeout=180, check=True):
        self.calls.append(args)
        if "apply" in args and any("30-market-query-svc.yaml" in str(a) for a in args):
            # 恢复 Deployment 到清单版本 v1-good；维护页仍由 close-maintenance-page 关闭
            self.world.release = "v1-good"
        elif "apply" in args and any(str(a).rstrip("/").endswith("deploy/k8s") for a in args):
            self.world.release = "v1-good"
            self.world.maintenance = False
        elif "set" in args and "env" in args:
            for arg in args:
                if str(arg).startswith("APP_VERSION="):
                    self.world.release = str(arg).split("=", 1)[1]
            self.world.maintenance = False
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def apply_baseline(self, namespace="dutyflow"):
        self.run("-n", namespace, "apply", "-f", "deploy/k8s")
        self.run("-n", namespace, "rollout", "status", "deployment/market-query-svc", "--timeout=120s")
        self.run("-n", namespace, "rollout", "status", "deployment/market-entry", "--timeout=120s")

    def set_release(self, release, latency_ms, namespace="dutyflow"):
        self.run("-n", namespace, "set", "env", "deployment/market-query-svc", "APP_VERSION=" + release, "DEFAULT_LATENCY_MS=" + str(latency_ms))
        self.run("-n", namespace, "rollout", "status", "deployment/market-query-svc", "--timeout=120s")


def _setup(monkeypatch, tmp_path):
    world = FakeWorld()
    users_file = tmp_path / "demo_users.txt"
    users_file.write_text("oncall=p1\napprover1=p2\napprover2=p3\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("WEBHOOK_TOKEN=t\nADMIN_USERNAME=opsadmin\n", encoding="utf-8")
    monkeypatch.setattr(demo_seed, "raw_request", world.raw_request)
    monkeypatch.setattr(demo_seed, "http_get", world.http_get)
    monkeypatch.setattr(demo_seed, "Kubectl", lambda binary="kubectl": FakeKubectl(world))
    monkeypatch.setattr(demo_seed, "create_silence", lambda url, seconds: "sil-test")
    monkeypatch.setattr(demo_seed, "delete_silence", lambda url, sid: True)
    monkeypatch.setattr(demo_seed, "prom_active_alerts", lambda url: [])
    monkeypatch.setattr(demo_seed, "shutil", SimpleNamespace(which=lambda *a, **k: "/usr/local/bin/kubectl"))
    monkeypatch.setenv("DUTYFLOW_ADMIN_PASSWORD", ADMIN_PASSWORD)
    argv = ["--env-file", str(env_file), "--demo-users", str(users_file), "--webhook-token", "t", "--admin-username", "opsadmin"]
    return world, argv


def test_full_flow_with_fake_backend(monkeypatch, tmp_path, capsys):
    """整条 main()：预检 → 临时覆盖/静默 → A/B/C → 清理 → 终态核对 → 汇总输出。"""
    world, argv = _setup(monkeypatch, tmp_path)
    code = demo_seed.main(argv)
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert "演示基线已就绪" in captured.out
    assert "A 已恢复" in captured.out and "B 待处置" in captured.out and "C 处理中" in captured.out
    assert "事故 3（待处置 1 / 处理中 1 / 已恢复 1）" in captured.out
    # 终态：3 事故、4 run、2 导出；临时覆盖已清、基线 v1-good、维护页关闭
    assert sorted(world.incidents) == [1, 2, 3]
    assert {i: inc["status"] for i, inc in world.incidents.items()} == {1: "resolved", 2: "open", 3: "acknowledged"}
    assert [(r["incident_id"], r["runbook_name"], r["status"]) for r in world.runs.values()] == [
        (1, "rollback-market-query", "succeeded"),
        (2, "open-maintenance-page", "pending_approval"),
        (3, "rollback-market-query", "rolled_back"),
        (3, "close-maintenance-page", "succeeded"),
    ]
    assert set(world.postmortems) == {1, 3}  # B 未填写复盘
    assert world.postmortems[1]["response_review"]  # A 复盘完整
    assert world.postmortems[3]["impact_note"] and world.postmortems[3]["root_cause"]
    assert world.exports == [(1, "zip", "EV-TEST-000001"), (3, "json", "EV-TEST-000002")]
    assert world.override is None
    assert world.release == "v1-good" and world.maintenance is False


def test_failure_cleans_up_and_returns_nonzero(monkeypatch, tmp_path, capsys):
    """中途失败：finally 必须清除临时覆盖并把基线恢复到 v1-good/入口 200，退出码 1。"""
    world, argv = _setup(monkeypatch, tmp_path)

    def boom(**kwargs):
        raise demo_seed.SeedFailure("[B] 模拟失败")

    monkeypatch.setattr(demo_seed, "seed_b", boom)
    code = demo_seed.main(argv)
    captured = capsys.readouterr()
    assert code == 1
    assert "造数未完成：[B] 模拟失败" in captured.err
    assert "已尽力恢复基线" in captured.err
    assert world.override is None
    assert world.release == "v1-good" and world.maintenance is False
    assert "[清理]" in captured.out and "基线已恢复" in captured.out

