# M2：真实告警与值班状态机（Alertmanager → 事故 → ack/resolve → MQ 通知）

 > 状态：**代码、测试、脚本、本地验证、界面截图与云端验收均已完成（2026-12-24）**；云主机部署与验收步骤见第 9 节，验收记录见 [docs/evidence/M2-cloud-acceptance.md](evidence/M2-cloud-acceptance.md)。
> 对应路线图：[ROADMAP.md](ROADMAP.md) M2；前置阶段：[M1.5-AUTH-UI.md](M1.5-AUTH-UI.md)。

## 1. 这一阶段做了什么

M1/M1.5 只能用 curl 模拟告警，事故只能看不能处置。M2 把链路补成真实闭环：

- **真实告警链路**：新增合成行情演示服务 `market-query-svc`，Prometheus 每 5s 抓取 `/metrics`，`HighLatency` 规则（`/quote` P99 > 0.8s 持续 15s）→ Alertmanager（`group_wait 5s`）→ Nginx → DutyFlow webhook 自动建单；告警恢复后 Alertmanager 发送 `resolved` 通知；
- **值班状态机**：`open → acknowledged → resolved`，支持页面表单与 JSON API 两套入口；记录首次响应时间、恢复时间、全程用时、操作者（来自登录会话，不信任请求头）与处置备注；每次流转写时间线 + 审计链；
- **告警恢复语义**：`resolved` 通知只更新告警状态、写 `alert_resolved` 事件与 `alert.resolved` 审计，**不自动关闭事故**——事故闭环必须由值班员显式 resolve，避免告警抖动掩盖问题；
- **RabbitMQ 进入主链路**：`dutyflow.events` topic exchange，`incident.created/acknowledged/resolved` 事件由独立消费者 `app/workers/notifier.py` 消费，写入 `notifications`（`event_key` 唯一幂等）并打印「模拟值班群」通知；消费者可重启后继续消费；
- **迁移体系**：`sql/002_m2_notifications.sql` + `scripts/migrate.py`（`schema_migrations` 记账，MySQL 按序执行、SQLite 走 `create_all`）；
- **验收脚本与测试**：`scripts/smoke_m2.py`（默认 12 步，含真实延迟注入→Prometheus→Alertmanager→建单→表单处置→告警恢复→通知落库）与 `tests/test_m2.py`、`tests/test_m2_demo.py`；当前 `pytest` 39 passed。

## 2. 运行架构（Compose 9 个服务）

```text
  值班员浏览器 ──▶ :8080 Nginx ──▶ app:8000 (FastAPI + 控制台)
  m2_trigger_latency.py ──▶ :9102 market-query-svc (/quote 延迟注入)
                                │ /metrics  (Prometheus 每 5s 抓取)
                                ▼
                         prometheus:9090  ── HighLatency 规则(for 15s) ──▶ alertmanager:9093
                                                                              │ webhook + Bearer token
                                                                              ▼
                                                              Nginx :8080 /api/v1/webhooks/alertmanager
                                                                              │
                                                                              ▼
                                                    app:8000 建单/ack/resolve ──▶ MySQL（事故/告警/时间线/审计/通知）
                                                                              │                └──▶ Redis（去重/会话）
                                                                              ▼ 事件（best-effort, 提交后发布）
                                                                        RabbitMQ dutyflow.events
                                                                              │ notifications 队列
                                                                              ▼
                                                                            notifier ──▶ MySQL notifications（幂等） + stdout「模拟值班群」
```

- 端口暴露：只有 Nginx `8080:80` 对公网；`market-query-svc:9102`、`prometheus:9090`、`alertmanager:9093` 以及 MySQL/Redis/RabbitMQ 均只绑 `127.0.0.1`（验收时可在云主机本地 curl / 端口转发查看）。
- 新增镜像：`prom/prometheus:v2.55.1`、`prom/alertmanager:v0.27.0`；`market-query-svc` 由仓库内 `Dockerfile` 构建（`python:3.11-slim`）。
- 资源：在 4C8G 上实测（云端验收后回填）——预期 Prometheus/Alertmanager 常驻占用约 300–600MB；TSDB 保留 3 天，演示数据量很小。

### 2.1 组件分工（M2 视角）

| 组件 | M2 承担的事 |
| --- | --- |
| **Nginx** | 公网唯一入口；同时作为 Alertmanager webhook 的调用地址（compose 内 `http://nginx/api/v1/webhooks/alertmanager`），带 `X-Real-IP` 透传给 app 记录操作 IP |
| **MySQL** | 新增 `notifications` 表；`incidents` 增加 `acknowledged_at/resolved_at` 的使用；`alerts` 的 `status/ends_at` 在告警恢复时更新；`incident_events` 新增 `incident_acknowledged/incident_resolved/alert_resolved`；`audit_logs` 新增 `incident.acknowledged/incident.resolved/alert.resolved`；`schema_migrations` 记录迁移 |
| **Redis** | 告警去重（沿用 M1）+ 单用户会话（M1.5）；M2 不新增 Redis 结构 |
| **RabbitMQ** | 首次进入业务主链路：`dutyflow.events` topic exchange；`incident.events`（TTL 24h，供 M5 复盘/回放复用）与 `notifications` 两个 durable 队列，绑定键 `incident.#` |
| **Docker / Compose** | 9 服务一键编排；named volumes 持久化 MySQL/Redis/RabbitMQ/Prometheus/Alertmanager 数据 |
| **Prometheus** | 抓取 `market-query-svc:9102/metrics`（5s），每 5s 评估 `HighLatency`；`for: 15s` 去抖；告警发给 `alertmanager:9093` |
| **Alertmanager** | 分组（`alertname`、`service`）、`group_wait 5s`、`group_interval 10s`、`repeat_interval 2m`；`send_resolved: true`；Bearer token 从只读挂载的 `/etc/alertmanager/webhook_token` 读取 |
| **market-query-svc** | 合成行情查询演示服务：`/quote`、`/admin/latency`、`/metrics`、`/healthz`；数据纯随机合成，不接真实行情、不访问外网 |
| **notifier** | 独立容器/进程 `python -m app.workers.notifier`：消费 `notifications` 队列，幂等落库并打印模拟值班群消息；支持 `--once` 排空队列 |

## 3. 告警链路与配置

### 3.1 演示服务 `market-query-svc`

- `GET /quote?symbol=600519.SH`：返回合成报价；受当前注入延迟影响；计入直方图 `http_request_duration_seconds`（label `endpoint="/quote"`）。
- `POST /admin/latency?ms=900`（也支持 JSON / 表单；范围 0–5000ms）：设置 `/quote` 的注入延迟；非法值 400 且不改状态；`GET /admin/latency` 查看当前值。
- `GET /healthz`：健康检查；**不计入** `/quote` 直方图、不受延迟影响。
- `GET /metrics`：Prometheus 指标，含 `http_request_duration_seconds_bucket`。
- 安全：仅绑定 `127.0.0.1:9102`；代码在 `demo/market-query-svc/`；详见其 [README](../demo/market-query-svc/README.md)。

### 3.2 Prometheus 规则（`deploy/prometheus/alerts.yml`）

```yaml
alert: HighLatency
expr: histogram_quantile(0.99, sum(rate(http_request_duration_seconds_bucket{job="market-query-svc"}[30s])) by (le)) > 0.8
for: 15s
labels: { severity: critical, service: market-query-svc, team: dutyflow }
annotations:
  summary: 行情查询接口 P99 延迟超过 800ms
  description: 行情查询接口 P99 延迟当前为 {{ printf "%.2f" $value }} 秒，已超过阈值 0.8 秒，请检查 market-query-svc。
```

- `scrape_interval: 5s`、`evaluation_interval: 5s`、规则组 `interval: 5s`；`for: 15s` + 规则评估 + `group_wait 5s` 叠加，注入延迟后通常 20–40s 内收到 webhook；
- `HighLatency` 标签会被 Alertmanager 带入 webhook payload，建单后事故 `severity=critical`、`service=market-query-svc`；
- 规则仅 1 条，后续可按需加 `ErrorRateHigh`、`QuoteStale`（本轮浏览器截图用模拟 webhook 种过这两类，规则未上线）。

### 3.3 Alertmanager 配置（`deploy/alertmanager/alertmanager.yml`）

- `route`：默认 receiver `dutyflow-webhook`；`group_by: [alertname, service]`；`group_wait: 5s`、`group_interval: 10s`、`repeat_interval: 2m`；`resolve_timeout: 1m`；
- `webhook_configs.url: http://nginx/api/v1/webhooks/alertmanager`，`send_resolved: true`；
- Bearer token：`authorization.credentials_file: /etc/alertmanager/webhook_token`；该文件由 `scripts/m2_prepare.sh` 从项目根 `.env` 的 `WEBHOOK_TOKEN` 生成（无换行、`chmod 600`），只读挂载；仓库不包含任何 token；
- **`user: "0:0"` 的原因**：官方 `prom/alertmanager` 镜像默认以 `nobody` 运行，读不了 600 的 host 挂载文件；改为 root 运行才能读取 credentials_file（该容器只在内网、无公网端口）。Prometheus 同样设 `user: "0:0"`，避免 named volume 首次由 root 创建后 TSDB 目录不可写；
- 模板/配置变更后：`docker compose restart alertmanager`（只重建容器不够时用 `up -d --force-recreate alertmanager`）。

### 3.4 触发脚本 `scripts/m2_trigger_latency.py`

仅标准库，Python 3.9+；用于本地/云端一键注入延迟并压测 `/quote`：

```bash
python3 scripts/m2_trigger_latency.py --seconds 45 --latency-ms 900 --concurrency 4
# 可选：--query-url http://127.0.0.1:9102  --keep（结束后不复位延迟，便于连续观察）
```

流程：`POST /admin/latency?ms=N` → 并发请求 `/quote` 持续 N 秒 → 结束复位 `ms=0`；退出码 0 成功、1 压测期有请求失败、2 参数/连接/设置/复位失败、130 Ctrl-C。**该脚本在云主机（或能访问 9102 的机器）上运行**；`smoke_m2.py` 会自动以子进程方式调用它。

## 4. 事故状态机

```text
open ──acknowledge──▶ acknowledged ──resolve──▶ resolved
  │                                              ▲
  └──────────────── resolve（隐式确认）──────────┘
```

| 当前状态 | 操作 | 结果 | 冲突码（HTTP 409 / 表单 notice） |
| --- | --- | --- | --- |
| open | acknowledge | → acknowledged；写 `acknowledged_at`；事件 `incident_acknowledged`；审计 `incident.acknowledged`；发 `incident.acknowledged` 事件 | — |
| acknowledged | acknowledge | 拒绝 | `already_acknowledged`（表单 `?notice=already_acknowledged`） |
| open / acknowledged | resolve | → resolved；写 `resolved_at`；open 直接 resolve 时补记 `acknowledged_at` 并标 `implicit_ack: true`；事件 `incident_resolved`；审计 `incident.resolved`；发 `incident.resolved` 事件 | — |
| resolved | acknowledge / resolve | 拒绝 | `already_resolved` |
| 不存在 | 任意 | 404 `{"detail":"incident not found"}` | — |

实现位置：`app/services/incident_actions.py`（状态机、审计、事件）、`app/api/incidents.py`（JSON API）、`app/main.py`（表单路由与 notice 映射）、`templates/incident.html`（处置面板/闭环卡片/提示横幅）。

- **操作者**：`user:<登录用户名>`，由中间件写入 `request.state.user`；`app/webmeta.py` 的 `actor_for()` 只从会话取，**不接受 `X-Actor` 请求头**（`smoke_m2.py` 专门用 `X-Actor: user:evil` 验证审计仍记 `user:opsadmin`）；
- **处置备注**：表单/API 均可选，trim 后截断到 300 字符；写入时间线消息（`值班员确认接手：<note>` / `值班员标记事故已恢复：<note>`）、事件 payload、审计 payload；
- **IP**：`_client_ip` 优先 `X-Real-IP`（Nginx 透传），其次 `X-Forwarded-For` 首段，写入事件/审计 payload；
- **页面提示**：表单提交成功 303 到 `/incidents/{id}?notice=acked|resolved`，页面顶部渲染绿色提示条；冲突 303 到 `?notice=already_acknowledged|already_resolved`，渲染琥珀提示条；直接访问带未知 notice 的 URL 不显示；
- **并发**：两个请求同时处置同一事故时，后提交者在事务里读到已变更状态并得到 409/notice，不会重复写时间线/审计；
- **表单确认**：open 状态「直接标记恢复」按钮带 `data-confirm`，由 `app.js` 的 `initConfirms()` 弹浏览器原生确认框，防止误触闭环。

### 4.1 告警恢复（`resolved` webhook）

`app/services/alert_ingest.py`：

- 仅 `resolved` 的 webhook：按 `groupKey`（哈希为 `source_key`）找事故；找不到再用指纹回溯最近关联事故；都没有 → 返回 `ignored`（不单独建档）；
- 找到事故：把 payload 中与已有告警指纹匹配、且当前非 resolved 的 `Alert` 置为 `resolved`、写 `ends_at`；追加 `alert_resolved` 时间线事件与一条 `alert.resolved` 审计（payload 含 `incident_status` 与 `note: 告警恢复不自动关闭事故，需值班员显式 resolve`）；
- 重复的 resolved 通知：`alerts_resolved=0`、`duplicate=true`、返回「已记录过，不重复写入」，不重复写事件/审计；
- 同一 webhook 同时含 firing 与 resolved：firing 沿用建单/去重逻辑；若命中去重，则对已有事故追加 resolved 处理并返回 `alerts_resolved` 数量；
- **事故状态不变**：告警恢复后事故仍为 open/acknowledged，直到值班员 resolve。

## 5. 事件总线与通知幂等

### 5.1 发布端（`app/messaging.py`）

- 拓扑：exchange `dutyflow.events`（topic，durable）；队列 `incident.events`（durable，`x-message-ttl=86400000`）与 `notifications`（durable），均以 `incident.#` 绑定；路由键 = `event_type`；
- 消息：`content_type=application/json`、`delivery_mode=2`、`message_id=event_id`、`type=event_type`；payload 由 `build_incident_event()` 生成：`event_id`（uuid4 hex）、`event_type`、`incident_id/no`、`title/service/severity/status`、`actor`、`message`、`note`、`alert_count`、`occurred_at`；
- 发布时机：**业务事务提交之后**、best-effort；发布失败只 `logger.warning`，不影响建单/处置；`MESSAGING_BACKEND=memory` 时写内存列表（测试/本地无 RabbitMQ 用）；
- 每次发布短连接（M2 事件量小，换取简单与断线自愈）。

### 5.2 消费端（`app/workers/notifier.py`）

- `python -m app.workers.notifier` 常驻；`--once` 用 `basic_get` 抽干队列后退出（验收/测试用）；SIGTERM/SIGINT 优雅退出；
- `prefetch=10`；每条消息：解析 JSON → `process_event()` → 成功 `basic_ack`；坏 JSON 直接 ack（毒消息不阻塞）；处理异常回滚、`sleep(1)` 后 `basic_nack(requeue=True)`；
- 断线重连：`run_forever` 捕获 `pika` 异常，`reconnect_delay=3s` 后重连；消费循环 `inactivity_timeout=1.0` 便于响应停止信号；
- **幂等**：`event_key = event_id[:64]`；先查 `notifications.event_key`，已存在只记日志；并发下依赖唯一索引 `uk_notifications_event_key`，`IntegrityError` 回滚后读回已有记录；
- 落库字段：`event_key`、`event_type`、`incident_id`（仅当事故仍存在才写，否则 NULL）、`incident_no`、`channel='simulated-oncall'`、`message`、`payload_json`（含 event_id/incident_no/title/service/severity/status/actor/message/note/occurred_at）、`created_at`；
- 消息格式：`【模拟值班群】{message}｜级别 {severity}｜服务 {service}｜操作者 {actor}`（≤500 字符）；同时 `logger.info` 输出；
- `CHANNEL='simulated-oncall'`：**不接真实 IM**（钉钉/飞书/企业微信），只落库 + 容器日志；这是 M2 有意的范围控制。

### 5.3 已知取舍：没有 outbox

发布在 commit 之后、best-effort：极端情况下（进程在 commit 后、publish 前崩溃，或 RabbitMQ 不可用）会丢通知；业务数据与审计链不受影响。M5 可加 outbox 表 + 补偿扫描；面试时按「数据库是事实源，事件是派生通知」解释。

消费端重启/重复投递安全（event_key 唯一）；未 ack 的消息在 RabbitMQ 中保留，消费者恢复后继续消费。

## 6. 数据与迁移

### 6.1 `sql/002_m2_notifications.sql`

- `notifications`：`id`、`event_key`（UNIQUE）、`event_type`、`incident_id`（FK → incidents.id, ON DELETE SET NULL）、`incident_no`、`channel`、`message`、`payload_json`、`created_at`；索引 `event_type/incident_id/created_at`；InnoDB/utf8mb4；
- `incidents.acknowledged_at/resolved_at`、`alerts.status/ends_at` 等列在 M1 的 `sql/001_init.sql` 中已存在，M2 未改 001；
- `schema_migrations` 由 `scripts/migrate.py` 自动创建。

### 6.2 `scripts/migrate.py`

```bash
# 云主机（在 app 容器内执行，镜像已有依赖与环境变量）
docker compose exec app python scripts/migrate.py --status
docker compose exec app python scripts/migrate.py
```

- MySQL：创建 `schema_migrations`（如无）→ 按文件名排序执行未登记的 `sql/*.sql` → 每个文件成功后写入版本；`001_init.sql` 全部是 `CREATE TABLE IF NOT EXISTS`，在已有库上可安全重放并补记账；
- SQLite（本地）：走 `Base.metadata.create_all`，不执行 MySQL 方言 SQL；
- 只做前向迁移；回滚靠部署前备份/快照（见第 9 节）；
- 迁移是幂等的：重复执行输出 `already`/`nothing to do`。

## 7. 配置清单（`.env` 新增/变更）

| 变量 | 值/说明 |
| --- | --- |
| `WEBHOOK_TOKEN` | **必须改为随机强值**（如 `openssl rand -hex 16`）；`m2_prepare.sh` 拒绝 `dev-webhook-token*`、`change-me*`、`changeme*` 等占位值；改后需重启/重建 app 与 alertmanager |
| `MESSAGING_BACKEND` | 云端 `rabbitmq`（默认）；本地无 RabbitMQ 用 `memory` |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD_HASH` | 沿用 M1.5；`smoke_m2.py` 交互输入密码，不读明文 |
| `SESSION_BACKEND` / `DEDUPE_BACKEND` | 云端保持 `redis`；本地 `memory` |
| `COOKIE_SECURE` | 当前公网 HTTP，保持 `false`；上 HTTPS 后改 `true` |

新增服务不引入新密钥；Alertmanager 的 token 文件由 `scripts/m2_prepare.sh` 从 `.env` 派生（`deploy/alertmanager/webhook_token` 已在 `.gitignore`）。

## 8. 本地验证记录（2026-12-23，Windows，无 Docker daemon）

环境：`.venv`（Python 3.13）、SQLite `dev.db`、`DEDUPE_BACKEND=memory`、`SESSION_BACKEND=memory`、`MESSAGING_BACKEND=memory`；真实 Prometheus/Alertmanager/RabbitMQ 只能在云上 Compose 验证。

- 自动化测试：`.venv\Scripts\python.exe -m pytest -q` → **39 passed, 1 warning**（StarletteDeprecationWarning，可忽略）；覆盖 `tests/test_m2.py`（状态机、API/表单、并发冲突、audit、actor 不可伪造、通知幂等、resolved 处理、迁移脚本等）与 `tests/test_m2_demo.py`（演示服务 `/quote`/`/admin/latency`/`/metrics`/healthz）；
- 冒烟（无真实告警链路）：`python scripts/smoke_m2.py --skip-alert --skip-queue-check` → **9/9 步，`M2 SMOKE PASSED`**（run=20261223071928，建单 `INC-20261223-465909`，ack/resolve/409/闭环页/审计/登出旧 Cookie 重放拦截均通过）；
- 浏览器实测（`.preview/capture-m2.mjs`，Edge headless + CDP）：种子 3 条事故（A=HighLatency/critical，B=ErrorRateHigh/warning，C=QuoteStale/warning；其中 C 先经 API ack），完整走通：登录 → 控制台 → 打开 B → 打开 A 填备注点「确认接手」→ `?notice=acked` → 填备注点「标记恢复」→ `?notice=resolved` → 回控制台 → 移动端 390px 三页；
- 浏览器断言：控制台初始统计 3/2/1/0、筛选 全部3/待处置2/处理中1/已恢复0、审计链校验通过；open 页按钮 `[确认接手, 直接标记恢复]`；acked 页 notice「已确认接手」、按钮 `[标记恢复]`、时间线 3 条；resolved 页 notice「已标记恢复」、闭环卡片「事故已闭环 恢复于 … · 全程 9 秒」、时间线 4 条、审计 3 条；移动端无横向溢出（`scrollWidth=clientWidth=390`，表格 wrap 360/360），处置按钮整行；控制台/详情无 JS/CSP 错误；
- 截图（`docs/evidence/ui/`）：`m2-console-desktop.png`、`m2-incident-open-desktop.png`、`m2-incident-acked-desktop.png`、`m2-incident-resolved-desktop.png`、`m2-console-after-desktop.png`、`m2-console-mobile.png`、`m2-incident-open-mobile.png`、`m2-incident-resolved-mobile.png`；均已人工审阅；
- 本地遗留：`dev.db` 有 3 条演示事故（id=1 resolved A、id=2 acknowledged C、id=3 open B）；`uvicorn` 监听 `127.0.0.1:8000`（仅本机调试）；
- 说明：本地 SQLite 模式下 `scripts/init_db.py` 或 `scripts/migrate.py` 都可建表；曾遇到 `dev.db` 为 0 字节导致 `no such table: audit_logs`，重建即可。

## 9. 云主机更新与验收（在 `47.106.37.90` 执行）

前置：云主机当前在 `be53fa0`（或 `cb9e9b1`），`.env` 已有 `WEBHOOK_TOKEN` 与管理员凭据，Compose 栈在运行；安全组只放行 22 与 8080。

### 9.1 更新代码

GitHub 已可用 SSH push，优先直接 `git pull`（如尚未配置云主机 SSH key，仍可用 bundle）：

```bash
cd /opt/dutyflow
git status --short          # 应为干净
git fetch origin main && git merge --ff-only origin/main
git log --oneline -1        # 应为 M2 提交
```

若用 bundle：本地 `git bundle create D:\dsh\dutyflow.bundle --all` → `scp` 到 `/opt/` → `git fetch /opt/dutyflow.bundle main && git merge --ff-only FETCH_HEAD`。

### 9.2 准备 token 与配置

```bash
# 确认 .env 里的 WEBHOOK_TOKEN 是随机强值；若仍是占位值，先改：
#   sed -i "s/^WEBHOOK_TOKEN=.*/WEBHOOK_TOKEN=$(openssl rand -hex 16)/" .env
# 确认 MESSAGING_BACKEND 未显式设为 memory（缺省即 rabbitmq）
bash scripts/m2_prepare.sh
```

预期输出 token 字节数与 `600` 权限，并提示若改过 token 需重建 app 与 alertmanager。

### 9.3 构建与启动

```bash
# 首次会拉取 prom/prometheus:v2.55.1、prom/alertmanager:v0.27.0；国内慢可先单独 pull：
docker pull prom/prometheus:v2.55.1
docker pull prom/alertmanager:v0.27.0
docker compose up -d --build
docker compose ps
```

预期 9 个服务：`mysql/redis/rabbitmq/app/nginx/market-query-svc/prometheus/alertmanager/notifier` 均为 Up（前三个与 market-query-svc 为 healthy；notifier 无 healthcheck，Up 即可）；端口：nginx `0.0.0.0:8080`，其余数据库/中间件/观测组件仅 `127.0.0.1`。

> 若之前改过 `WEBHOOK_TOKEN`，或 `alertmanager` 启动早于 token 文件生成：`docker compose up -d --force-recreate app alertmanager`，并 `docker compose restart nginx`。

### 9.4 迁移数据库

```bash
docker compose exec app python scripts/migrate.py --status
docker compose exec app python scripts/migrate.py
docker compose exec app python scripts/migrate.py --status   # 001/002 均为 applied
```

预期：`applying 001_init.sql`（已有库上全部 IF NOT EXISTS，安全）→ `applied`；`applying 002_m2_notifications.sql` → `applied`。

### 9.5 端到端验收脚本（约 2–4 分钟）

```bash
python3 scripts/smoke_m2.py
# 提示输入值班员 opsadmin 的密码（不回显）；也可 DUTYFLOW_ADMIN_PASSWORD 环境变量传入（注意 shell history）
```

`smoke_m2.py` 默认 12 步：① healthz/readyz；② 匿名拦截（notifications 401、ack/resolve API 401、表单 303）；③ 登录；④ 建确定性事故；⑤ API ack（伪造 `X-Actor` 无效、重复 409）；⑥ API resolve（重复 409、闭环页）；⑦ 通知落库（三类事件、event_key 唯一、模拟值班群格式）；⑧ 审计链 valid；⑨ **真实链路**：运行 `m2_trigger_latency.py --seconds 45`，等待新 `HighLatency` 事故（无 `run` 标签、labels 含 service/team），断言 alertname/severity/status/labels；⑩ 表单 ack/resolve（`?notice=acked|resolved`、闭环页）；⑪ 等待告警恢复（`alerts[0].status=resolved`、`alert_resolved` 事件、`alert.resolved` 审计、事故保持 resolved；再 verify）；⑫ 登出与旧 Cookie 重放拦截；输出 **`M2 SMOKE PASSED`**。

可选参数：`--skip-alert`（不跑真实链路，9 步）、`--skip-queue-check`、`--alert-seconds 45`、`--alert-wait 90`、`--resolve-wait 90`。

### 9.6 浏览器验收（人工/截图）

1. 打开 `http://47.106.37.90:8080` → 登录 `opsadmin`；
2. 控制台应至少看到 3 条事故（M1 旧数据 + smoke 新建的 HighLatency）；
3. 打开最新 `market-query-svc: 行情查询接口 P99 延迟超过 800ms` 事故 → 处置面板「先止损失，再定位」；填备注 → 点「确认接手」→ 顶部绿色提示「已确认接手」，状态变「处理中」，时间线新增「确认接手」，审计新增 `incident.acknowledged`；
4. 填备注 → 点「标记恢复」→ 提示「已标记恢复」，状态「已恢复」，闭环卡片显示恢复时间与全程用时，时间线新增「事故恢复」，审计新增 `incident.resolved`；
5. 返回控制台：统计与行状态更新；审计链仍「校验通过」；
6. 可选：在云主机上实时看通知：`docker compose logs -f --tail=20 notifier`（应出现「【模拟值班群】…」）；
7. 截图建议：控制台、open 事故、acked 事故、resolved 事故、移动端各 1 张。

### 9.7 证据归档

```bash
cd /opt/dutyflow && mkdir -p docs/evidence
python3 scripts/smoke_m2.py | tee docs/evidence/M2-smoke.txt
docker compose ps > docs/evidence/M2-compose-ps.txt
docker compose logs --tail=40 notifier > docs/evidence/M2-notifier.log
docker compose logs --tail=60 prometheus > docs/evidence/M2-prometheus.log
docker compose logs --tail=60 alertmanager > docs/evidence/M2-alertmanager.log
curl -sS http://127.0.0.1:9090/api/v1/rules > docs/evidence/M2-prometheus-rules.json
curl -sS http://127.0.0.1:9090/api/v1/targets > docs/evidence/M2-prometheus-targets.json
curl -sS http://127.0.0.1:8080/healthz > docs/evidence/M2-healthz.json
curl -sS http://127.0.0.1:8080/readyz > docs/evidence/M2-readyz.json
```

回传：`scp "root@47.106.37.90:/opt/dutyflow/docs/evidence/M2-*" "D:\dsh\dutyflow\docs\evidence\"`；截图存 `docs/evidence/ui/cloud-m2/`。注意 `.gitignore` 忽略 `*.log`，证据日志需 `git add -f` 入库。

### 9.8 回滚

```bash
# 代码回滚（保留数据卷）：
git checkout <上一个提交>
docker compose up -d --build --remove-orphans
docker compose restart nginx
# 说明：notifications 表与 schema_migrations 保留无副作用；agent/alertmanager 卷可保留。
# 彻底回滚：docker compose down（不要加 -v，除非确认丢弃数据）。
```

### 9.9 云端验收结果（2026-12-24）

**已通过**：云上 `main` @ `442ba72`；`m2_prepare.sh`、`migrate.py`（001 `applied` + 002 `applied`）、`docker compose restart nginx`、`smoke_m2.py` 12/12（`run=20261224015339`，`M2 SMOKE PASSED`）均成功；9 个服务全部 Up；证据 9 个文件已回传 `docs/evidence/M2-*`。

- 真实告警链：注入 900ms 延迟 45s（成功 200 / 失败 0 / 已复位）→ `INC-20261224-CB249B`（`id=5`）27.1s 内自动建单 → 表单 ack/resolve → 告警恢复事件 `alert_resolved` + 审计 `alert.resolved`（事故保持 resolved）；
- 通知：`#4`、`#5` 各三类事件落库，`event_key` 无重复；`M2-notifier.log` 可见「【模拟值班群】…」与 `notification stored`；
- 公网独立复核（2026-12-24 09:59–10:02 CST）：匿名 `/` → `303 /login`、M2 API → `401`；登录后 5 条事故（`id=5/4` resolved、`id=1/2/3` open）、6 条通知、审计链 `valid entries=26`；`id=5` 详情闭环卡片 + 「告警已恢复」；`id=3` 详情处置表单可用；登出后旧 Cookie 重放被拦；
- 界面：本地 8 张 `m2-*.png` 已审阅通过；云端浏览器人工验收 4 张截图（`cloud-m2-console.png`、`cloud-m2-incident-resolved.png`、`cloud-m2-incident-open.png`、`cloud-m2-incident-acked.png`）已回传 `docs/evidence/ui/cloud-m2/`：控制台 5 条事故（全部 5 / 待处置 2 / 处理中 1 / 已恢复 2）、`#5` 闭环含「告警恢复」时间线与 4 条审计存证、`#3` 待处置→确认接手「处理中」；公网复核 `#3 acknowledged_at=2026-12-24T02:05:33Z`、通知 7 条、审计 valid entries=31。详见 [evidence/M2-cloud-acceptance.md](evidence/M2-cloud-acceptance.md) 第 3.2 节。

完整记录、经验与遗留见 [evidence/M2-cloud-acceptance.md](evidence/M2-cloud-acceptance.md)。

## 10. 排障表

| 现象 | 优先检查 | 处理 |
| --- | --- | --- |
| `docker compose up` 拉 prometheus/alertmanager 超时 | 与 M1 镜像超时同因 | 确认 `/etc/docker/daemon.json` 有 ACR + `https://docker.m.daocloud.io`、`https://docker.1ms.run`；先 `docker pull` 再 up |
| alertmanager 日志报 `permission denied` 读 `/etc/alertmanager/webhook_token` | 容器用户/文件权限 | 确认 compose 中 alertmanager `user: "0:0"`；token 文件 600 root |
| alertmanager 日志 `401 Unauthorized` / webhook 返回 401 | token 不一致 | `bash scripts/m2_prepare.sh` 重新生成；`docker compose up -d --force-recreate app alertmanager` |
| 注入延迟后 90s 没建单 | ① `docker compose logs --tail=100 prometheus`；② `curl -sS http://127.0.0.1:9090/api/v1/rules` 看 `HighLatency` 是否 firing；③ `curl -sS http://127.0.0.1:9090/api/v1/alerts`；④ alertmanager 日志 | 确认 `m2_trigger_latency.py` 打的是 `127.0.0.1:9102` 且 `/metrics` 有 `http_request_duration_seconds_bucket`；触发时长至少 45s（`for 15s` + 评估 5s + `group_wait 5s`）；检查 Alertmanager 是否 `send_resolved`/URL 正确 |
| `notifications` 为空 | `docker compose logs --tail=80 notifier`；`docker compose exec rabbitmq rabbitmqctl list_queues name messages` | 确认 notifier 已启动、`MESSAGING_BACKEND=rabbitmq`、迁移已执行；未 ack 的消息会保留并重试 |
| notifier 报 `Table 'dutyflow.notifications' doesn't exist` | 迁移未跑 | `docker compose exec app python scripts/migrate.py`，随后 notifier 重试消费 |
| 告警恢复后事故仍是 open | 设计如此 | 值班员需显式「标记恢复」；告警恢复只更新告警与时间线/审计 |
| 移动端/桌面样式异常 | 浏览器缓存旧 CSS/JS | 当前资源 URL 带 `?v=4`；硬刷新（Ctrl+F5） |
| `smoke_m2` 第 9/11 步超时 | 等待时间受 CPU/负载影响 | 增大 `--alert-wait 120 --resolve-wait 120`；先看 prometheus/alertmanager 日志；本地 SQLite 无法跑真实链路 |

## 11. 已知限制（M2）

- Prometheus/Alertmanager 单实例，无 HA；TSDB 保留 3 天，演示足够；
- 只有 `HighLatency` 一条真实规则；`ErrorRateHigh`/`QuoteStale` 仅在 UI 演示脚本里用 webhook 模拟；
- 通知只落库 + 容器日志（模拟值班群），不接真实钉钉/飞书/企业微信；无升级/值班表；
- 事件发布 best-effort，无 outbox；极少数情况下通知会丢（业务与审计不受影响）；
- 消费者单实例；重复投递由 `event_key` 唯一键幂等；没有死信队列（坏 JSON 直接 ack）；
- 事故状态无「误报/忽略」分支；无自动关闭（有意如此）；resolved 后不可重开；
- 操作者仅单用户 `opsadmin`；无多角色/审批（M3）；无 CSRF token、无登录限速（M3/加固）；
- 审计链仍为单实例追加（M4 做行锁/串行）；
- `notifications` 表无清理任务，长期运行需按时间归档；
- `alertmanager`/`prometheus` 端口仅 `127.0.0.1`，云上不能直接远程访问 UI；如需临时查看用 `ssh -L 9090:127.0.0.1:9090 root@47.106.37.90`（或 `docker compose exec`）；
- `X-Actor` 已废弃，不再作为身份来源；M2 部分文档/阶段计划里「暂用 X-Actor」已被实际实现取代（以代码为准）。

## 12. 文件清单（M2 新增/改动）

**新增**

- `demo/market-query-svc/{app.py,requirements.txt,Dockerfile,README.md}`
- `deploy/prometheus/{prometheus.yml,alerts.yml}`；`deploy/alertmanager/{alertmanager.yml,README.md}`
- `app/services/incident_actions.py`、`app/messaging.py`、`app/webmeta.py`、`app/workers/{__init__.py,notifier.py}`、`app/api/notifications.py`
- `sql/002_m2_notifications.sql`、`scripts/migrate.py`、`scripts/m2_prepare.sh`、`scripts/m2_trigger_latency.py`、`scripts/smoke_m2.py`
- `tests/test_m2.py`、`tests/test_m2_demo.py`
- 截图：`docs/evidence/ui/m2-*.png`（8 张）

**改动**

- `app/api/incidents.py`（ack/resolve API）、`app/services/alert_ingest.py`（resolved 处理、事件发布）、`app/main.py`（表单路由、notice、标签）、`app/models.py`（Notification）、`app/schemas.py`（请求/输出）、`app/config.py`（`messaging_backend`）、`templates/{incident,index,base}.html`、`app/static/{app.css,app.js}`、`docker-compose.yml`（5 个新服务）、`.env.example`、`.gitignore`、`requirements-dev.txt`（`prometheus-client`）
- 文档：`README.md`、`docs/ROADMAP.md`、本文件

## 13. 下一步（M3）

- Runbook DSL + plan 预览 + dry-run；
- 多角色 RBAC（requester/approver/admin）替换单用户；四眼审批（申请人 ≠ 审批人，两名不同审批人）；
- 交易时段变更冻结 + break-glass；
- 审批/执行幂等、审计链并发加固（或按 ROADMAP 放 M4）；验收：无审批不能执行、自审批被拒、冻结时段被拒、全程审计。
