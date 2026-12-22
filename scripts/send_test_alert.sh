#!/usr/bin/env bash
# 发送一条模拟 Alertmanager webhook；连续执行两次可验证 Redis 去重不会重复建单。
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8080}"
TOKEN="${DUTYFLOW_WEBHOOK_TOKEN:-dev-webhook-token}"

echo "POST ${BASE_URL}/api/v1/webhooks/alertmanager"
curl -sS -X POST "${BASE_URL}/api/v1/webhooks/alertmanager" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer ${TOKEN}" \
  -d @- <<'JSON'
{
  "version": "4",
  "groupKey": "alertname=HighLatency,service=market-query-svc",
  "status": "firing",
  "receiver": "dutyflow",
  "groupLabels": {
    "alertname": "HighLatency",
    "service": "market-query-svc"
  },
  "commonLabels": {
    "alertname": "HighLatency",
    "service": "market-query-svc",
    "severity": "critical",
    "env": "demo"
  },
  "commonAnnotations": {
    "summary": "行情查询接口 P99 延迟超过 800ms",
    "description": "demo 行情服务 market-query-svc 在 10:05 UTC 出现 P99 延迟升高，可能影响盘前查询。"
  },
  "externalURL": "http://alertmanager:9093",
  "alerts": [
    {
      "status": "firing",
      "labels": {
        "alertname": "HighLatency",
        "service": "market-query-svc",
        "severity": "critical",
        "env": "demo",
        "instance": "market-query-svc-7d9c:9102"
      },
      "annotations": {
        "summary": "行情查询接口 P99 延迟超过 800ms",
        "description": "demo 行情服务 market-query-svc 在 10:05 UTC 出现 P99 延迟升高，可能影响盘前查询。"
      },
      "startsAt": "2026-12-23T10:05:00Z",
      "endsAt": "0001-01-01T00:00:00Z",
      "generatorURL": "http://prometheus:9090/graph?g0.expr=histogram_quantile(0.99,rate(http_request_duration_seconds_bucket[5m]))",
      "fingerprint": "d1e2f3a4b5c6d7e8"
    }
  ]
}
JSON
echo
