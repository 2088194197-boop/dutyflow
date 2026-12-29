"""M6：演示造数脚本（scripts/demo_seed.py）的纯函数与边界测试（不依赖 k3s）。

真实造数流程需要 k3s/Alertmanager/Prometheus，由云端验收覆盖；这里覆盖参数校验、dry-run、
载荷构造、静默/告警清理辅助逻辑与等待器，避免脚本在云上因低级错误失败。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import demo_seed


def test_webhook_payload_shape_and_resolved_pairing():
    firing = demo_seed.webhook_payload(
        alertname="HighLatency",
        severity="critical",
        run="demo-1-a",
        fingerprint="demo-1-a",
        release="v2-bad-demo-1",
        summary="行情查询接口 P99 延迟超过 800ms",
        description="测试告警",
        starts_at="2026-12-29T02:00:00Z",
    )
    assert firing["version"] == "4"
    assert firing["status"] == "firing"
    assert firing["groupKey"] == "alertname=HighLatency,service=market-query-svc,run=demo-1-a"
    assert firing["commonLabels"]["service"] == "market-query-svc"
    assert firing["commonLabels"]["release"] == "v2-bad-demo-1"
    assert firing["commonLabels"]["severity"] == "critical"
    alert = firing["alerts"][0]
    assert alert["status"] == "firing"
    assert alert["fingerprint"] == "demo-1-a"
    assert alert["startsAt"] == "2026-12-29T02:00:00Z"
    assert alert["endsAt"] == "0001-01-01T00:00:00Z"
    assert alert["labels"]["alertname"] == "HighLatency"
    assert alert["annotations"]["summary"] == "行情查询接口 P99 延迟超过 800ms"

    resolved = demo_seed.webhook_payload(
        alertname="HighLatency",
        severity="critical",
        run="demo-1-a",
        fingerprint="demo-1-a",
        release="v2-bad-demo-1",
        summary="行情查询接口 P99 延迟超过 800ms",
        description="测试告警",
        starts_at="2026-12-29T02:00:00Z",
        status="resolved",
        ends_at="2026-12-29T02:01:00Z",
    )
    assert resolved["status"] == "resolved"
    assert resolved["groupKey"] == firing["groupKey"]
    assert resolved["alerts"][0]["status"] == "resolved"
    assert resolved["alerts"][0]["fingerprint"] == alert["fingerprint"]
    assert resolved["alerts"][0]["labels"] == alert["labels"]
    assert resolved["alerts"][0]["endsAt"] == "2026-12-29T02:01:00Z"


def test_read_demo_users_and_env_file_parsing(tmp_path):
    users_file = tmp_path / "demo_users.txt"
    users_file.write_text(
        "# 注释行\noncall = p1\napprover1=p2\n\napprover2=p3\nbroken-line\n",
        encoding="utf-8",
    )
    assert demo_seed.read_demo_users(users_file) == {
        "oncall": "p1",
        "approver1": "p2",
        "approver2": "p3",
    }
    assert demo_seed.read_demo_users(tmp_path / "missing.txt") == {}

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\nWEBHOOK_TOKEN=abc=def\nADMIN_USERNAME='opsadmin'\nQUOTED=\"x y\"\nEMPTY=\n",
        encoding="utf-8",
    )
    env = demo_seed.load_env_file(env_file)
    assert env["WEBHOOK_TOKEN"] == "abc=def"
    assert env["ADMIN_USERNAME"] == "opsadmin"
    assert env["QUOTED"] == "x y"
    assert env["EMPTY"] == ""
    assert demo_seed.load_env_file(tmp_path / "missing.env") == {}


def test_header_is_case_insensitive_and_short_truncates():
    assert demo_seed.header({"Set-Cookie": "a=1", "Location": "/"}, "set-cookie") == "a=1"
    assert demo_seed.header({"set-cookie": "b=2"}, "Set-Cookie") == "b=2"
    assert demo_seed.header({}, "location") == ""
    assert demo_seed.short("abcdef", 4) == "abc…"
    assert demo_seed.short("abc", 10) == "abc"
    assert demo_seed.short("a\nb\tc", 10) == "a b c"


def test_wait_for_returns_value_and_times_out():
    calls = {"n": 0}

    def probe():
        calls["n"] += 1
        return "ok" if calls["n"] >= 2 else None

    assert demo_seed.wait_for("probe", probe, timeout=1.0, interval=0.0) == "ok"
    assert calls["n"] == 2

    with pytest.raises(demo_seed.SeedFailure) as excinfo:
        demo_seed.wait_for("永不满足", lambda: None, timeout=0.05, interval=0.01)
    assert "等待超时" in str(excinfo.value)
    assert "永不满足" in str(excinfo.value)


def test_health_version_and_entry_info_parse(monkeypatch):
    def fake_get(url, timeout=8.0):
        if url.endswith("/healthz"):
            return 200, {"Content-Type": "application/json"}, json.dumps({"status": "ok", "version": "v1-good"}).encode()
        return 200, {"Content-Type": "application/json"}, b'{"service":"market-query-svc","version":"v1-good"}'

    monkeypatch.setattr(demo_seed, "http_get", fake_get)
    assert demo_seed.health_version("http://query:30002") == "v1-good"
    assert demo_seed.entry_info("http://entry:30080")[0] == 200

    monkeypatch.setattr(demo_seed, "http_get", lambda url, timeout=8.0: (503, {}, b"maintenance"))
    assert demo_seed.health_version("http://query:30002") is None
    assert demo_seed.entry_info("http://entry:30080")[0] == 503


def test_entry_ready_checks_status_and_version(monkeypatch):
    """入口就绪探针：200 且 version=v1-good 才算就绪（容忍 JSON 空格；503/其它版本/非 JSON 均否）。"""
    monkeypatch.setattr(
        demo_seed, "http_get",
        lambda url, timeout=8.0: (200, {"Content-Type": "application/json"}, b'{"service":"market-query-svc", "version": "v1-good"}'),
    )
    assert demo_seed.entry_ready("http://entry:30080", "v1-good") is True
    assert demo_seed.entry_ready("http://entry:30080", "v2-bad") is False

    monkeypatch.setattr(demo_seed, "http_get", lambda url, timeout=8.0: (503, {"Content-Type": "text/html"}, b'{"version":"v1-good"}'))
    assert demo_seed.entry_ready("http://entry:30080", "v1-good") is False

    monkeypatch.setattr(demo_seed, "http_get", lambda url, timeout=8.0: (200, {}, b"<html>not json</html>"))
    assert demo_seed.entry_ready("http://entry:30080", "v1-good") is False


def test_prom_active_alerts_filters_and_handles_errors(monkeypatch):
    payload = {
        "status": "success",
        "data": {
            "alerts": [
                {"state": "firing", "labels": {"alertname": "HighLatency", "release": "v2-bad-demo-1"}},
                {"state": "pending", "labels": {"alertname": "HighLatency", "release": "v1-good"}},
                {"state": "inactive", "labels": {"alertname": "HighLatency", "release": "v2-bad-demo-1"}},
            ]
        },
    }
    monkeypatch.setattr(demo_seed, "http_get", lambda url, timeout=8.0: (200, {}, json.dumps(payload).encode()))
    alerts = demo_seed.prom_active_alerts("http://prom:9090")
    assert alerts is not None and len(alerts) == 2
    assert [a["state"] for a in alerts] == ["firing", "pending"]

    monkeypatch.setattr(demo_seed, "http_get", lambda url, timeout=8.0: (0, {}, b""))
    assert demo_seed.prom_active_alerts("http://prom:9090") is None


def test_wait_no_active_alerts(monkeypatch):
    class FakeTime:
        def __init__(self):
            self.t = 0.0

        def monotonic(self):
            self.t += 1.0
            return self.t

        def sleep(self, seconds):
            pass

    releases = ["v2-bad-demo-1"]
    monkeypatch.setattr(demo_seed, "prom_active_alerts", lambda url: [{"state": "firing", "labels": {"release": "v2-bad-demo-1"}}])
    # 有活动告警且超时 -> False；模拟时间自增避免真实 sleep 与死循环。
    monkeypatch.setattr(demo_seed, "time", FakeTime())
    assert demo_seed._wait_no_active_alerts("http://prom:9090", releases, timeout=1.0) is False

    # 告警属于其他 release -> 立即 True。
    monkeypatch.setattr(demo_seed, "prom_active_alerts", lambda url: [{"state": "firing", "labels": {"release": "v1-good"}}])
    assert demo_seed._wait_no_active_alerts("http://prom:9090", releases, timeout=1.0) is True

    # 查询失败 -> 保守返回 False（保留静默）。
    monkeypatch.setattr(demo_seed, "prom_active_alerts", lambda url: None)
    assert demo_seed._wait_no_active_alerts("http://prom:9090", releases, timeout=1.0) is False


def test_silence_helpers(monkeypatch):
    captured = {}

    def fake_raw(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["body"] = kwargs.get("body")
        if method == "POST":
            return 200, {}, b'{"silenceID":"sil-123"}'
        return 200, {}, b""

    monkeypatch.setattr(demo_seed, "raw_request", fake_raw)
    sid = demo_seed.create_silence("http://am:9093", 360)
    assert sid == "sil-123"
    assert captured["url"] == "http://am:9093/api/v2/silences"
    assert captured["body"]["matchers"][0]["value"] == "HighLatency|ErrorRateHigh"
    assert captured["body"]["matchers"][0]["isRegex"] is True
    assert captured["body"]["createdBy"] == "dutyflow-demo-seed"
    assert captured["body"]["matchers"][0]["name"] == "alertname"

    assert demo_seed.delete_silence("http://am:9093", "sil-123") is True
    assert captured["method"] == "DELETE"
    assert captured["url"] == "http://am:9093/api/v2/silence/sil-123"

    monkeypatch.setattr(demo_seed, "raw_request", lambda method, url, **kwargs: (500, {}, b"err"))
    assert demo_seed.create_silence("http://am:9093", 360) is None
    assert demo_seed.delete_silence("http://am:9093", "sil-123") is False


def test_dry_run_does_not_require_token_or_users(tmp_path, capsys):
    code = demo_seed.main([
        "--dry-run",
        "--env-file", str(tmp_path / "none.env"),
        "--demo-users", str(tmp_path / "none.txt"),
    ])
    out = capsys.readouterr().out
    assert code == 0
    assert "dry-run" in out
    assert "未读取到" in out
    assert "A 已恢复" in out and "B 待处置" in out and "C 处理中" in out


def test_real_run_prechecks_fail_fast(tmp_path, capsys, monkeypatch):
    users_file = tmp_path / "demo_users.txt"
    users_file.write_text("oncall=p1\napprover1=p2\napprover2=p3\n", encoding="utf-8")
    env_file = tmp_path / "none.env"

    # 1) 无 WEBHOOK_TOKEN
    code = demo_seed.main(["--env-file", str(env_file), "--demo-users", str(users_file)])
    assert code == 1
    assert "WEBHOOK_TOKEN" in capsys.readouterr().err

    # 2) 有 token 但没有演示账号文件
    code = demo_seed.main([
        "--env-file", str(env_file), "--demo-users", str(tmp_path / "missing.txt"),
        "--webhook-token", "t", "--kubectl", "kubectl",
    ])
    assert code == 1
    assert "未读取到演示账号" in capsys.readouterr().err

    # 3) 有 token + 演示账号，但 kubectl 不存在
    code = demo_seed.main([
        "--env-file", str(env_file), "--demo-users", str(users_file),
        "--webhook-token", "t", "--kubectl", str(tmp_path / "no-such-kubectl"),
    ])
    assert code == 1
    assert "未找到 kubectl" in capsys.readouterr().err

    # 4) 全部就绪但拿不到管理员密码（非交互 stdin）-> 取消
    monkeypatch.setattr(demo_seed.getpass, "getpass", lambda prompt="": (_ for _ in ()).throw(EOFError()))
    code = demo_seed.main([
        "--env-file", str(env_file), "--demo-users", str(users_file),
        "--webhook-token", "t", "--kubectl", "kubectl",
    ])
    assert code == 1
    assert "已取消" in capsys.readouterr().err


def test_alert_recovery_keeps_acknowledged():
    """A 步 ack 后告警恢复只更新告警/时间线，状态应保持 acknowledged；其它状态视为异常。

    回归 M6 首跑：脚本曾误断言状态为 open（实际 ack 后为 acknowledged），导致 A 步误报失败。
    """
    demo_seed.check_alert_recovery_keeps_acknowledged({"status": "acknowledged"})
    for bad in ("open", "resolved", None, ""):
        with pytest.raises(demo_seed.SeedFailure) as exc:
            demo_seed.check_alert_recovery_keeps_acknowledged({"status": bad})
        assert "不应自动关单" in str(exc.value)
