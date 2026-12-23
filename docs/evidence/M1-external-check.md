# M1 云端验收：公网只读复核（2026-12-23）

- 目标：`http://47.106.37.90:8080`（阿里云 ECS，Rocky Linux 9.8，4C8G / 60G）
- 复核时间：2026-12-23 11:08 CST（UTC 03:08）
- 方式：从本地 Windows 通过公网发起**只读**请求；不写数据、不读取服务器 `.env`。
- 原始响应：本目录 `M1-external/`（`healthz.json`、`readyz.json`、`incidents.json`、`incident-1.json`、`audit-verify.json`、`homepage.html`、`incident-1.html`、`homepage.headers.txt`）。

## 复核结果

| 检查项 | 请求 | 实测结果 |
| --- | --- | --- |
| 存活 | `GET /healthz` | `200`，`{"status":"ok","app":"DutyFlow","environment":"dev","checks":{}}` |
| 就绪 | `GET /readyz` | `200`，`database=ok`，`dedupe=ok`，`dedupe_backend=redis` |
| 事故列表 | `GET /api/v1/incidents` | `200`，1 条：`INC-20261223-68FFB7`，`critical` / `open` / `market-query-svc` |
| 事故详情 | `GET /api/v1/incidents/1` | `200`，1 条告警；2 条时间线（`incident_created`、`alert_received`）；1 条审计（`incident.created`） |
| 审计链 | `GET /api/v1/audit/verify` | `200`，`{"valid":true,"entries":1,"broken_at":null,"reason":null}` |
| 控制台首页 | `GET /` | `200`，由 `Server: nginx` 返回；页面包含 `INC-20261223-68FFB7` 与“当前事故 1” |
| 事故详情页 | `GET /incidents/1` | `200`；包含告警明细（1）、时间线（2）、审计链（1） |

## 与 smoke 脚本的对应关系

- 事故由用户在本机执行 `python3 scripts/smoke_m1.py` 产生，创建时间 `2026-12-23T03:06:03Z`（CST 11:06:03）；
- 列表只有 1 条事故、详情只有 1 条告警，与脚本“同一 payload 连发两次，第二次返回 `duplicate: true` 且不新建事故”的断言一致；
- 时间线包含 `incident_created` 与 `alert_received`，审计记录为 `incident.created`，审计验链 `valid: true`；
- 完整 smoke 输出归档见本目录 `M1-smoke.txt`（由用户回传后补入）；本文件只记录可从公网独立复核的部分。
