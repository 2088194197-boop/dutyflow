# market-query-svc（合成行情演示服务）

DutyFlow M2 告警链路的演示用行情查询服务：行情数据纯合成，不接真实行情、不访问外部网络，仅用于通过延迟注入触发 Prometheus `HighLatency` 告警。

- 端点：`GET /healthz`、`GET /quote?symbol=600519.SH`、`GET /admin/latency`、`POST /admin/latency?ms=900`（0–5000 毫秒）、`GET /metrics`（Prometheus 直方图 `http_request_duration_seconds`）。
- 本地启动：在 `demo/market-query-svc` 目录执行 `uvicorn app:app --host 127.0.0.1 --port 9102`。
- 免责声明：所有价格与涨跌幅均为随机合成数据，不代表任何真实证券行情，不构成投资建议。
