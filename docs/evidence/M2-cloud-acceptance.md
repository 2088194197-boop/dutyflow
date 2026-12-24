# M2 云端验收记录（2026-12-24）

- 目标：`http://47.106.37.90:8080`（阿里云 ECS 华南1深圳，Rocky Linux 9.8，4C8G / 60G；仅 Nginx `8080` 对外，MySQL/Redis/RabbitMQ/Prometheus/Alertmanager/market-query-svc 只绑 `127.0.0.1`）
- 验收时间：2026-12-24 09:52–10:02 CST（UTC 01:52–02:02）
- 云上版本：`/opt/dutyflow` `main` @ `442ba72`（M2 代码 `0246bbc`、`a35a508`、镜像内 SQL 修复 `bc7e0bc`、M1 复盘 `442ba72`）；从 GitHub 匿名 HTTPS `git fetch` 后 `git merge --ff-only` 更新
- 账号：`opsadmin`（仅密码哈希在 `/opt/dutyflow/.env` 的 `ADMIN_PASSWORD_HASH`；本文不记录明文密码、哈希、Cookie 与会话值）
- 结论：**M2 云端验收通过**——真实告警链路、状态机、告警恢复、RabbitMQ 通知、迁移、鉴权与审计链在云主机上全部验证通过；`pytest` 39 passed（本地）、`smoke_m2.py` 12/12 `M2 SMOKE PASSED`（云端）。

## 1. 云主机侧证据（用户执行、已回传）

原始文件：`M2-smoke.txt`、`M2-compose-ps.txt`、`M2-healthz.json`、`M2-readyz.json`、`M2-prometheus-rules.json`、`M2-prometheus-targets.json`、`M2-notifier.log`、`M2-prometheus.log`、`M2-alertmanager.log`。

### 1.1 部署与迁移

- `bash scripts/m2_prepare.sh`：从 `.env` 读取 `WEBHOOK_TOKEN` 写入 `deploy/alertmanager/webhook_token`（`chmod 600`，无换行）；
- `docker compose up -d --build`：9 个服务全部启动（见 1.2）；
- `docker compose exec app python scripts/migrate.py`：
  - `applying 001_init.sql (5 statements) ... applied`
  - `applying 002_m2_notifications.sql (2 statements) ... applied`
- `docker compose restart nginx`：app 重建后重启 Nginx 重新解析 upstream（否则 502）；
- 就绪检查：`GET /` → `303` 到 `/login`；`/readyz` → `database=ok`、`dedupe=ok`、`dedupe_backend=redis`。

### 1.2 服务状态（`M2-compose-ps.txt`，09:57 CST 抓取）

| 服务 | 镜像 | 状态 | 端口 |
| --- | --- | --- | --- |
| nginx | `nginx:1.27-alpine` | Up（healthy），本次重启 | `0.0.0.0:8080->80` |
| app | `dutyflow-app` | Up，本次重建 | 仅内部 `8000/tcp` |
| notifier | `dutyflow-notifier` | Up，本次新增 | 仅内部 `8000/tcp` |
| market-query-svc | `dutyflow-market-query-svc` | Up（healthy），本次新增 | `127.0.0.1:9102` |
| prometheus | `prom/prometheus:v2.55.1` | Up，本次新增 | `127.0.0.1:9090` |
| alertmanager | `prom/alertmanager:v0.27.0` | Up，本次新增 | `127.0.0.1:9093` |
| mysql | `mysql:8.0` | Up（healthy），数据卷保留 | `127.0.0.1:3306` |
| redis | `redis:7-alpine` | Up（healthy），数据卷保留 | `127.0.0.1:6379` |
| rabbitmq | `rabbitmq:3.13-management-alpine` | Up（healthy），数据卷保留 | `127.0.0.1:5672/15672` |

mysql/redis/rabbitmq 已运行约 23 小时（M1.5 时的数据卷保留）；app/nginx/notifier/prometheus/alertmanager/market-query-svc 为本次重建/新增。

### 1.3 健康检查（`M2-healthz.json` / `M2-readyz.json`）

- `/healthz`：`200`，`{"status":"ok","app":"DutyFlow","environment":"dev","checks":{}}`；
- `/readyz`：`200`，`{"status":"ok",...,"checks":{"database":"ok","dedupe":"ok","dedupe_backend":"redis"}}`。

### 1.4 端到端 smoke：12/12，`M2 SMOKE PASSED`

运行：`python3 scripts/smoke_m2.py 2>&1 | tee docs/evidence/M2-smoke.txt`（`run=20261224015339`，`http://127.0.0.1:8080`，约 2 分钟）

| 步骤 | 实测结果 |
| --- | --- |
| 1 healthz / readyz | ok（`dedupe_backend=redis`） |
| 2 匿名拦截 | M2 API `401`（incidents / notifications / ack / resolve），表单 action `303 -> /login` |
| 3 登录 | ok（会话 Cookie 下发） |
| 4 webhook 建单 | `INC-20261224-6FA3CF`（`id=4`） |
| 5 API 确认接手 | `acknowledge ok`；`actor=user:opsadmin`（请求头 `X-Actor: user:evil` 被忽略）；重复 ack `409` |
| 6 API 标记恢复 | `resolved`（`id=4`）；重复 resolve `409`；闭环页可打开 |
| 7 通知落库 | `#4` 三类：`incident.created` / `incident.acknowledged` / `incident.resolved` |
| 8 审计链 | valid（`entries=20`） |
| 9 真实告警链路 | `m2_trigger_latency.py --seconds 45` 注入 900ms；`INC-20261224-CB249B`（`id=5`）在 **27.1s** 内自动建单；trigger 摘要：配置 900ms / 持续 45s / 实际 45.2s / 并发 4 / 成功 200 / 失败 0 / 已复位=是 |
| 10 表单处置真实事故 | 表单 ack → `acknowledged`；表单 resolve → `resolved`（`id=5`） |
| 11 告警恢复 | `alert_resolved` 事件出现；incident 保持 `resolved`；审计含 `alert.resolved`（`entries=24`）；真实事故三类通知落库 |
| 12 登出与重放 | 登出撤销会话；旧 Cookie 重放被拦 |

### 1.5 Prometheus / Alertmanager / notifier 证据

- `M2-prometheus-targets.json`：`market-query-svc:9102` 目标 `health=up`，`scrapeInterval=5s`，`lastScrape=2026-12-24T01:57:46Z`；
- `M2-prometheus-rules.json`：规则组 `dutyflow-alerts` / `HighLatency`，表达式 `histogram_quantile(0.99, sum by (le) (rate(http_request_duration_seconds_bucket{job="market-query-svc"}[30s]))) > 0.8`，`for=15s`，`health=ok`；抓取时 `state=inactive`（告警已恢复，符合预期；firing→webhook 建单已由 smoke 第 9 步证明）；
- `M2-alertmanager.log`：`alertmanager 0.27.0` 启动、成功加载 `/etc/alertmanager/alertmanager.yml`、监听 `[::]:9093`；
- `M2-notifier.log`：pika 1.5.2 连上 `rabbitmq:5672`；随后消费并落库 `id=5 event_key=806de2a3... incident.acknowledged`、`id=6 event_key=510192c5... incident.resolved`，日志含 `【模拟值班群】…` 消息；另有 pika `BlockingConnection` 弃用告警（pika 2.0 将移除，不影响当前功能，记入已知限制）；
- `M2-prometheus.log`：Prometheus 2.55.1 启动、TSDB 回放正常。

> 说明：仓库 `.gitignore` 忽略 `*.log`，证据日志用 `git add -f` 强制入库；`M2-notifier.log` 仅取 `--tail=40`，故只包含启动与最后两条通知，全部通知以数据库和 smoke 输出为准。

## 2. 公网独立复核（从本地 Windows 发起，2026-12-24 09:59–10:02 CST）

### 2.1 匿名访问

| 请求 | 实测结果 |
| --- | --- |
| `GET /` | `303`，`location: http://47.106.37.90:8080/login` |
| `GET /api/v1/incidents` | `401` |
| `GET /api/v1/notifications` | `401`（新增的 M2 读接口同样受登录保护） |

### 2.2 登录后的业务状态（curl，Cookie 不落盘、不记录值）

- 登录：`POST /login`（`opsadmin`）→ `303` 到 `/`；
- 事故列表（`GET /api/v1/incidents?limit=10`）：5 条——`id=5 INC-20261224-CB249B`（resolved，真实告警链）、`id=4 INC-20261224-6FA3CF`（resolved，smoke 建单）、`id=3/2/1`（open，M1/M1.5 旧数据）；
- 通知（`GET /api/v1/notifications?limit=20`）：6 条——`#5` 与 `#4` 各 `incident.created` / `incident.acknowledged` / `incident.resolved` 三条，`message` 均为 `【模拟值班群】…`，`event_key` 无重复；
- 审计链（`GET /api/v1/audit/verify`）：`valid=true`，`entries=26`（smoke 后 24 + 本次复核登录/登出 2）；
- 控制台 `GET /`：标题「值班台 · DutyFlow」、`事故值班台` 标题、账本 5 行、审计徽章「校验通过」；
- 真实链路事故 `GET /incidents/5`：状态「已恢复」；处置面板「事故已闭环，证据已归档」；时间线含「值班员标记事故已恢复：M2 验收：告警已恢复」「告警已恢复：HighLatency（critical）」；审计存证 4 条；
- 旧事故 `GET /incidents/3`：处置面板「先止损失，再定位」，存在 `action-form`（`POST /incidents/3/acknowledge`），按钮「确认接手 / 直接标记恢复」；
- 登出：`GET /logout` → `303 /login`；旧 Cookie 重放 `GET /` → `303 /login`、`GET /api/v1/incidents` → `401`。

## 3. 界面验收与截图

### 3.1 本地 headless Edge 实测（2026-12-23 15:22 CST，M2 代码 + SQLite/memory）

- 控制台 3 条事故（1 open / 1 acknowledged / 1 open）、筛选 全部 3 / 待处置 2 / 处理中 1 / 已恢复 0、`sidePanels=2`、审计校验通过、同步时间正常；
- 详情页三态：open（处置面板 + 备注框 + 确认接手/直接标记恢复）、acked（绿色「已确认接手」提示、时间线 3、审计 2）、resolved（「已标记恢复」提示、闭环卡片「恢复于…·全程 9 秒」、无表单、时间线 4、审计 3）；
- 移动端 390×844：控制台/详情无横向溢出（`scrollWidth=clientWidth=390`，表格卡片化 `wraps sw=cw=360`），按钮整行，闭环卡片正常；
- 控制台无 JS 异常 / 无 CSP 拦截 / 无失败请求；
- 截图（本地）：`docs/evidence/ui/m2-console-desktop.png`、`m2-incident-open-desktop.png`、`m2-incident-acked-desktop.png`、`m2-incident-resolved-desktop.png`、`m2-console-after-desktop.png`、`m2-console-mobile.png`、`m2-incident-open-mobile.png`、`m2-incident-resolved-mobile.png`。

### 3.2 云端浏览器人工验收（2026-12-24 10:05 CST，用户 Edge 实测，已回传）

在公网 `http://47.106.37.90:8080` 以 `opsadmin` 登录后操作，截图存 `docs/evidence/ui/cloud-m2/`：

| 截图 | 实测看到的内容 |
| --- | --- |
| `cloud-m2-console.png` | 值班台 5 条事故：`INC-20261224-CB249B`（#5，已恢复）、`INC-20261224-6FA3CF`（#4，已恢复）、`INC-20261223-519F61`（#3，处理中）、`INC-20261223-735330`（#2，待处置）、`INC-20261223-68FFB7`（#1，待处置）；统计 全部 5 / 待处置 2 / 处理中 1 / 已恢复 2；已存证 30 条、整链「校验通过」；审计流最新为「确认接手」（#0030） |
| `cloud-m2-incident-resolved.png` | `INC-20261224-CB249B`：HighLatency 告警「严重 · resolved」，开始 01:54:29 / 结束 01:55:24 UTC；时间线 5 条：事故建档 01:54:34、收到告警 01:54:34、确认接手 01:54:36（值班员确认接手：M2 验收：值班员已接手）、事故恢复 01:54:36（值班员标记事故已恢复：M2 验收：告警已恢复）、告警恢复 01:55:24（告警已恢复：HighLatency（critical））；审计存证 4 条（`#0021` 事故建档、`#0022` 确认接手、`#0023` 标记恢复、`#0024` 告警恢复），整链校验通过 |
| `cloud-m2-incident-open.png` | `INC-20261223-519F61`（#3）待处置：处置面板「先止损失，再定位」+ 备注框 + 「确认接手 / 直接标记恢复」；时间线 2 条；审计存证 1 条（`#0007` 事故建档） |
| `cloud-m2-incident-acked.png` | 在 #3 填备注并点「确认接手」后：顶部绿色「已确认接手」提示；状态「处理中」；生命周期「持续中 · 已 19 小时 51 分钟」；首次响应 2026-12-24 02:05:33 UTC；操作者 `user:opsadmin`；处置按钮变为「标记恢复」；时间线 3 条 |

复核（2026-12-24 10:08 CST，本地公网 curl，Cookie 不落盘）：`#3` 状态 `acknowledged`、`acknowledged_at=2026-12-24T02:05:33Z`；通知 7 条（`#3` 新增 1 条 `incident.acknowledged`）；审计链 `valid entries=31`（截图时 30 + 本次复核登录 1）；`/incidents/3` 出现 `POST /incidents/3/resolve` 表单、审计 2 条、时间线 3 条；控制台 5 行、处理中 1 / 已恢复 2、审计「校验通过」；登出 `303`。

> 说明：用户本轮在浏览器中只对 `#3` 做了「确认接手」（未点标记恢复），因此最终统计为 全部 5 / 待处置 2 / 处理中 1 / 已恢复 2，且 `#3` 留在「处理中」便于 M3 继续演示；表单「确认接手 → 标记恢复」的完整闭环已由 `smoke_m2.py` 第 10 步在真实告警事故 `#5` 上走通（`cloud-m2-incident-resolved.png` 即其结果）。

## 4. 遗留与经验

1. **合并冲突（已解决）**：云上昨天生成的 `docs/evidence/M1.5-*` 未跟踪文件与随后入仓的同名文件冲突，`git merge --ff-only` 失败；处理为 `mv docs/evidence/M1.5-* /opt/dutyflow-backup/` 后再 merge。以后证据统一先回传本地入仓，云上只保留运行时数据。
2. **Nginx upstream 缓存**：app 容器重建后必须 `docker compose restart nginx`，否则 Nginx 仍指向旧容器 IP 返回 502；已在 M2 文档与验收步骤中固化。
3. **镜像拉取**：本次新增 `prom/prometheus:v2.55.1`、`prom/alertmanager:v0.27.0` 经镜像加速正常拉取；如遇超时仍按 M1 记录用 `docker.m.daocloud.io` / `docker.1ms.run` 逐个拉取并 `docker tag`。
4. **Alertmanager 读 token**：官方镜像默认 `nobody` 读不了 `600` 的 `webhook_token`，compose 中显式 `user: "0:0"`；Prometheus 同理避免 TSDB 卷权限问题。
5. **通知投递**：`M2-notifier.log` 只保留末尾 40 行；后续归档可把 `--tail` 调到 120，或同时导出 `GET /api/v1/notifications` 作为完整证据。
6. **pika**：`BlockingConnection` 在 pika 2.0 将移除，当前锁定 pika 1.x；后续升级时切换到 `pika.Connection` 线程安全 API。
7. **待办**：GitHub 已推送（`origin/main = cc3b282`，含云端验收证据与 4 张云端截图）；安全组清理（删除 RDP 3389、SSH 限源）仍待确认；下一步 M3（Runbook DSL + 四眼审批 + 交易时段冻结）。
