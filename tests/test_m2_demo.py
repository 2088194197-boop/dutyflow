from __future__ import annotations

import importlib.util
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
DEMO_APP = ROOT / "demo/market-query-svc/app.py"
COUNT_RE = re.compile(r'^http_request_duration_seconds_count\{release="compose"\}\s+([0-9.eE+-]+)$', re.MULTILINE)


def _load_demo():
    spec = importlib.util.spec_from_file_location("dutyflow_demo_market_query", DEMO_APP)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def demo():
    return _load_demo()


@pytest.fixture
def demo_client(demo):
    demo.latency_ms = 0
    try:
        with TestClient(demo.app) as client:
            yield client
    finally:
        demo.latency_ms = 0


def _count(client) -> int:
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    match = COUNT_RE.search(metrics.text)
    if match is None:
        # Histogram 带 release 标签后，第一次 /quote 之前不会出现 count 序列。
        return 0
    return int(float(match.group(1)))


def test_healthz_and_quote_are_synthetic_and_decoupled(demo_client):
    health = demo_client.get("/healthz")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "service": "market-query-svc", "version": "compose"}

    index = demo_client.get("/")
    assert index.status_code == 200
    assert index.json()["service"] == "market-query-svc"
    assert index.json()["version"] == "compose"

    before = _count(demo_client)
    quote = demo_client.get("/quote?symbol=600519.SH")
    assert quote.status_code == 200
    body = quote.json()
    assert body["symbol"] == "600519.SH"
    assert 1600 <= body["price"] <= 1780
    assert -0.7 <= body["change_pct"] <= 0.7
    assert body["latency_ms"] == 0
    assert body["as_of"].endswith("Z")
    # 只有 /quote 计入直方图
    assert _count(demo_client) == before + 1

    other = demo_client.get("/quote?symbol=999999.SH")
    assert other.status_code == 200
    assert other.json()["symbol"] == "999999.SH"
    assert other.json()["price"] > 10


def test_latency_injection_affects_only_quote(demo_client):
    assert demo_client.get("/admin/latency").json() == {"latency_ms": 0}

    set_resp = demo_client.post("/admin/latency?ms=300")
    assert set_resp.status_code == 200
    assert set_resp.json() == {"latency_ms": 300}
    assert demo_client.get("/admin/latency").json() == {"latency_ms": 300}

    before = _count(demo_client)
    started = time.perf_counter()
    body = demo_client.get("/quote?symbol=600519.SH").json()
    elapsed = time.perf_counter() - started
    assert body["latency_ms"] == 300
    assert elapsed >= 0.28
    assert _count(demo_client) == before + 1

    # 健康检查不受延迟注入影响，也不计入直方图
    before_health = _count(demo_client)
    started = time.perf_counter()
    assert demo_client.get("/healthz").status_code == 200
    assert time.perf_counter() - started < 0.2
    assert _count(demo_client) == before_health

    # JSON body / form body / query 三种写法都支持
    assert demo_client.post("/admin/latency", json={"ms": 120}).json() == {"latency_ms": 120}
    assert demo_client.post("/admin/latency", data={"ms": "60"}).json() == {"latency_ms": 60}
    assert demo_client.post("/admin/latency?ms=0", json={"ms": 500}).json() == {"latency_ms": 0}
    assert demo_client.get("/admin/latency").json() == {"latency_ms": 0}


@pytest.mark.parametrize("raw", ["abc", "5001", "-1", "", "1.5", "true"])
def test_invalid_latency_is_rejected_without_changing_state(demo_client, raw):
    assert demo_client.post("/admin/latency?ms=250").json() == {"latency_ms": 250}
    bad = demo_client.post(f"/admin/latency?ms={raw}")
    assert bad.status_code == 400
    assert "between 0 and 5000" in bad.json()["detail"]
    assert demo_client.get("/admin/latency").json() == {"latency_ms": 250}


@pytest.mark.parametrize("payload", [{"ms": True}, {"ms": 1.5}, {"ms": {}}, {"ms": []}, {"other": 1}])
def test_invalid_json_latency_is_rejected(demo_client, payload):
    bad = demo_client.post("/admin/latency", json=payload)
    assert bad.status_code == 400
    assert demo_client.get("/admin/latency").json() == {"latency_ms": 0}


def test_metrics_expose_histogram_buckets_for_alert_rule(demo_client):
    demo_client.post("/admin/latency?ms=0")
    before = _count(demo_client)
    demo_client.get("/quote?symbol=600519.SH")
    demo_client.get("/quote?symbol=000001.SZ")
    metrics = demo_client.get("/metrics")
    assert metrics.status_code == 200
    assert metrics.headers["content-type"].startswith("text/plain")
    text = metrics.text
    for le in ("0.05", "0.1", "0.25", "0.5", "0.75", "0.8", "0.9", "1.0", "1.5", "2.0", "3.0", "5.0", "+Inf"):
        assert f'http_request_duration_seconds_bucket{{le="{le}",release="compose"}}' in text, le
    # /metrics 自身不 observe
    assert _count(demo_client) == before + 2
