# DutyFlow

> **面向金融值班的可执行 Runbook 与应急审计平台**
> 告警不是终点：从「告警 → 建单 → 定级 → 双人审批 → K8s/Nginx 止损 → 验证 → 证据链 → 回放复盘」，把值班处置变成可审计、可回滚、可演练的工程流程。

当前状态（2026-12-24）：**M1「告警 → 事故 → 去重 → 审计链」、M1.5「单用户登录 + 界面重做」与 M2「真实 Prometheus/Alertmanager 告警 + 值班状态机（ack/resolve）+ RabbitMQ 通知」均已在阿里云主机完成验收**（M1.5 记录见 [docs/evidence/M1.5-cloud-acceptance.md](docs/evidence/M1.5-cloud-acceptance.md)，M2 记录见 [docs/evidence/M2-cloud-acceptance.md](docs/evidence/M2-cloud-acceptance.md)，步骤见 [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md) 与 [docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md)；云上版本 `main` @ `442ba72`，`smoke_m2.py` 12/12 `M2 SMOKE PASSED`）。完整目标架构、M2–M6 里程碑与验收标准见 [docs/ROADMAP.md](docs/ROADMAP.md)。

---

## 1. 为什么做 DutyFlow

金融值班的痛点不是「没有告警」，而是告警之后：

- 同一组告警反复刷屏，值班人靠人脑记「这个是不是已经处理过」；
- 止损动作靠手敲 `kubectl` / 改 Nginx / 重启服务，没有统一前置检查、没有爆炸半径约束、没有回滚路径；
- 交易时段内谁都不敢动，但「能不能动、谁批准、动了什么、结果如何」没有证据链；
- 事故复盘靠回忆和聊天记录，无法还原「当时看到了什么、执行了哪一步、为什么回滚」。

DutyFlow 把**验证结果当作发布与处置的闸门**，把**Runbook 当作可执行、可审批、可回滚的代码**，而不是又一套工单或告警看板。

## 2. 与常见项目的差异

| 常见同类项目 | 通常做到哪 | DutyFlow 的不同 |
| --- | --- | --- |
| 工单 / 事故管理系统 | 建单、派单、填表、关闭 | 事故只是载体；核心是 Runbook 执行、审批、验证证据与回滚，处置动作本身带爆炸半径 |
| PagerDuty / 值班通知 | 电话、短信、升级、值班表 | 不重复造通知轮子；聚焦「告警之后的受控处置」，通知是外围能力 |
| Ansible / Rundeck / 脚本平台 | 批量执行、定时任务、资产编排 | 面向「事故态」：双人审批、交易时段变更冻结、先 dry-run 再执行、执行后验证、失败自动回滚、证据链 |
| Chaos Engineering 平台 | 注入故障，观察系统表现 | 不主动注入破坏；用最小范围的受控故障演练验证「发现 → 审批 → 止损 → 验证」全链路 |
| AIOps / 聊天机器人 | 告警聚合、根因推荐、对话问答 | 不承诺「AI 自动修故障」；把确定性、可审计的处置流程做扎实，AI 只做辅助摘要/建议 |

**四个创作点**：

1. **Runbook DSL**：YAML 描述前置条件、dry-run、动作、爆炸半径、回滚、验证；解析后生成可审阅的 plan。
2. **交易时段变更冻结**：A 股交易时段内默认禁止变更，只能走 break-glass 双人审批；时区、时段可配置。
3. **四眼审批**：申请人 ≠ 审批人，且需要两名不同审批人；审批、执行、回滚全部进审计链。
4. **事故回放与证据链**：审计记录按全局 hash chain 串联，可校验篡改；事故结束时生成可导出的时间线、动作、验证结果与复盘材料。

## 3. 当前已实现（M1 + M1.5 + M2）

**告警与建单（M1 / M2）**

- 真实告警链路：`market-query-svc`（合成行情演示服务）→ Prometheus `HighLatency` 规则（`/quote` P99 > 0.8s 持续 15s）→ Alertmanager（`group_wait 5s`、`send_resolved: true`）→ Nginx → `POST /api/v1/webhooks/alertmanager`（Bearer token）自动建单；
- 告警去重：先查 MySQL `source_key`，再用 Redis `SET NX EX` 抢锁；重复告警返回 `duplicate: true`，不重复建单；并发重复返回 `409 + Retry-After`；
- 告警恢复：`resolved` webhook 更新 `alerts.status/ends_at`、写 `alert_resolved` 事件与 `alert.resolved` 审计，**不自动关闭事故**；重复恢复通知幂等；
- 事故自动建单：`INC-YYYYMMDD-<6hex>`，按 critical > warning > info 定级，记录服务、摘要、告警指纹；

**值班处置（M2）**

- 状态机 `open → acknowledged → resolved`（open 可直接 resolve，并补记隐式确认）；resolved 后不可再操作；
- 页面处置面板：`确认接手` / `标记恢复`（open 直接恢复带二次确认）、可选处置备注（≤300 字）、操作者取自登录会话；
- JSON API：`POST /api/v1/incidents/{id}/acknowledge`、`POST /api/v1/incidents/{id}/resolve`；冲突 409、事故不存在 404；
- 时间线新增 `incident_acknowledged` / `incident_resolved` / `alert_resolved`；审计新增 `incident.acknowledged` / `incident.resolved` / `alert.resolved`；记录首次响应时间、恢复时间、全程用时、操作者与 IP；
- 操作者只来自登录会话（`user:<username>`），**不接受 `X-Actor` 请求头**；

**事件与通知（M2）**

- RabbitMQ topic exchange `dutyflow.events`；`incident.events`（TTL 24h）与 `notifications` 两个 durable 队列，绑定 `incident.#`；
- 事故 `created/acknowledged/resolved` 在事务提交后 best-effort 发布（发布失败只记 warning，不影响业务）；
- 独立消费者 `python -m app.workers.notifier`：`event_key=event_id` 唯一键幂等落库 `notifications`，并打印「**【模拟值班群】**」通知；支持 `--once`、断线重连、未 ack 消息重投；

**审计与安全（M1 / M1.5）**

- 审计链：`incident.created`、`incident.acknowledged`、`incident.resolved`、`alert.resolved`、`auth.login`、`auth.logout` 等动作追加 SHA-256 hash chain，`GET /api/v1/audit/verify` 全链校验并定位首个异常记录；
- 单用户登录（M1.5）：`opsadmin` 单账号 + PBKDF2-HMAC-SHA256（600k 迭代）密码哈希；Redis 服务端会话 + `HttpOnly; SameSite=Lax` Cookie；未登录页面 303 到 `/login`、API 返回 401；登录/登出写入审计链；
- 控制台：事故值班台（统计、筛选、审计链侧栏、服务分布、值班备忘、空状态）、事故详情（处置面板、告警明细、处置时间线、审计链存证、档案字段）、登录页、404 页；15 秒快照轮询，发现变化才刷新；移动端卡片式布局；统一「Ops Ledger」设计语言；

**验收与工具**

- 健康检查：`/healthz`、`/readyz`（数据库 + 去重存储）；
- `scripts/smoke_m1.py`：登录 + 建单/去重/审计链 10 步；`scripts/smoke_m2.py`：默认 12 步（真实延迟注入 → 告警 → 建单 → API/表单处置 → 告警恢复 → 通知落库 → 审计）；
- `scripts/set_admin_password.py`：生成/重置登录密码；`scripts/m2_prepare.sh`：从 `.env` 派生 Alertmanager token 文件；`scripts/migrate.py`：迁移记账；`scripts/m2_trigger_latency.py`：注入延迟并压测 `/quote`；`scripts/send_test_alert.sh`：手工模拟告警；
- 自动化测试：`pytest` 39 passed（M1/M1.5 15 + M2 24）。

> 尚未实现（按路线图推进）：多角色 RBAC、Runbook DSL、四眼审批、交易时段冻结、K8s/Nginx 真实执行、回放复盘、K8s 部署、真实 IM 通知、Grafana/Loki。

## 4. 架构

### 4.1 当前运行架构（Docker Compose，9 个服务）

```text
  值班员浏览器 ──▶ :8080 Nginx ──▶ app:8000 (FastAPI + 控制台) ──▶ MySQL / Redis / RabbitMQ
                                   ▲                │
  Alertmanager :9093 ──webhook─────┘                │ 提交后 best-effort 发布事件
      ▲                                             ▼
  prometheus:9090  ◀── /metrics 每 5s ──  market-query-svc:9102   dutyflow.events (topic)
      ▲                                     ▲                     ├─ incident.events (TTL 24h)
      │ HighLatency (P99>0.8s, for 15s)     │ /admin/latency      └─ notifications (durable)
      └─────────── 告警规则 ────────────────┘                              │
                                                        notifier ──▶ MySQL notifications（幂等）
                                                                 + stdout「模拟值班群」
```

只暴露 Nginx 的 `8080` 到公网；`market-query-svc:9102`、`prometheus:9090`、`alertmanager:9093` 与 MySQL/Redis/RabbitMQ 全部只绑 `127.0.0.1`。

登录链路：`POST /login` 校验 PBKDF2 密码哈希 → 生成随机会话 ID → Redis `dutyflow:session:<sid>` 存 `[username, password_fp]`（TTL 12h）→ 写 `HttpOnly; SameSite=Lax` Cookie；后续请求由中间件查 Redis 判定登录态。

### 4.2 目标架构（M4–M6，详细拆分见 ROADMAP）

```text
  Prometheus ──alert──▶ Alertmanager ──webhook──▶ Nginx ──▶ DutyFlow API/Worker
                                                          │
                       ┌──────────────────────────────────┼─────────────────┐
                       ▼                                  ▼                 ▼
                  MySQL 8.0                           Redis 7           RabbitMQ
              事故/审批/审计/回放                  去重/锁/幂等/状态    事件总线/通知
                                                          │
                       ┌──────────────────────────────────▼─────────────────┐
                       │  K8s（云上 k3s / 本地 3 节点 kubeadm）              │
                       │  DutyFlow app + executor(SAs/RBAC) + nginx +        │
                       │  market-query-svc（被测演示服务）                    │
                       └─────────────────────────────────────────────────────┘
```

### 4.3 组件分工（已用 / 目标阶段）

| 组件 | 在系统中的职责 | 当前状态 | 目标里程碑 |
| --- | --- | --- | --- |
| **Nginx** | 统一入口、反向代理、后续灰度/限流/维护页降级；Alertmanager webhook 也经它转发；执行器可通过改配置实现「维护页止损」 | 已作为唯一入口（8080→app:8000） | M4 增加维护页/限流动作，部署进 K8s |
| **MySQL 8.0** | 事故、告警、时间线、审计链（含登录/登出记录）、通知、Runbook 运行记录、审批记录等强一致数据 | 已建 5 表（incidents/alerts/incident_events/audit_logs/notifications）+ `schema_migrations` | M3/M4 扩表；M4 审计链改行锁串行 |
| **Redis 7** | 单用户会话（`dutyflow:session:<sid>`）、告警去重（SET NX EX）、并发控制、幂等键、状态缓存、限流 | 已用于去重 + 会话 | M3 审批/执行幂等、M4 运行锁 |
| **RabbitMQ** | 事件总线：事故事件、通知、异步消费者；比 Kafka 更省资源，适合 4C8G | **M2 已接主链路**（`dutyflow.events` + notifier） | M3 审批事件、M5 回放/复盘复用事件流 |
| **Docker / Compose** | 本地与云端 M1–M3 的一键部署、镜像构建、环境一致性 | 已提供 Dockerfile + 9 服务 compose | M4 镜像构建并导入 K8s；Compose 保留为回退方案 |
| **Kubernetes** | 运行 DutyFlow、演示行情服务、Nginx；ServiceAccount + RBAC 限定执行器只能操作指定资源；rollout undo / scale 等真实止损动作 | 未开始 | M4（云上 k3s 公网演示 + 本地 3 节点 kubeadm 验证） |
| **Prometheus + Alertmanager** | 采集演示服务指标、触发 `HighLatency` 告警并回调 DutyFlow；告警恢复通知 | **M2 已接入**（prometheus:v2.55.1 / alertmanager:v0.27.0） | M6 可选加 Grafana |
| **market-query-svc** | 合成行情演示服务：`/quote`、`/admin/latency`、`/metrics`、`/healthz`；延迟注入触发告警 | **M2 已接入**（仅 127.0.0.1:9102） | 保持为被测服务；M4 可部署进 K8s |
| **notifier** | 独立消费者：消费 `notifications` 队列，幂等落库并打印模拟值班群消息 | **M2 已接入**（compose 服务 `notifier`） | M3 扩审批通知；M6 可接真实 IM webhook |
| **Grafana / Loki** | 看板与日志聚合，辅助演示与排障 | 未开始 | M6 可选（时间不够可砍） |
| **ConfigMap / Nacos** | 配置与 Runbook 参数、交易时段、告警阈值；K8s 内用 ConfigMap，Nacos 为可选扩展 | 暂用 `.env` 与代码内配置 | M4 用 ConfigMap/Secret；Nacos 可选 |
| **Vault / SealedSecrets** | 生产密钥管理；当前用 `.env`（不进 Git）与 600 权限 token 文件 | 未开始 | M6 安全加固可选；至少 Secrets 不入库 |

> M1.5 的登录没有引入额外组件：`app/auth.py`（PBKDF2 哈希与 `next` 校验）、`app/sessions.py`（Redis/内存会话存储）与 `app/main.py` 中间件完成；Redis 不可用时按未登录处理（fail closed）。M2 的 MQ 通知没有接真实 IM，只落库 + 日志，属于有意的范围控制。

## 5. 快速开始

### 5.1 云主机 / 任意带 Docker 的 Linux（推荐，正式验收路径）

前置：Linux（Rocky 9 / Ubuntu 22.04+），4C8G 推荐（最低 2C4G 较紧），已装 Docker 与 Compose v2；安全组只放行 22、8080（以及后续需要的 80/443），**不要放行 3306 / 6379 / 5672 / 15672 / 9090 / 9093 / 9102**。

**全新部署**：

```bash
git clone <你的 dutyflow 仓库地址> dutyflow
cd dutyflow
cp .env.example .env
# 编辑 .env：至少改 WEBHOOK_TOKEN、MYSQL_ROOT_PASSWORD、MYSQL_PASSWORD、RABBITMQ_PASSWORD
# 密码只用字母数字，避免 URL 转义问题；WEBHOOK_TOKEN 用 openssl rand -hex 16
# 生成单用户登录凭据（写 ADMIN_USERNAME / ADMIN_PASSWORD_HASH，提示输入密码；不写明文）
python3 scripts/set_admin_password.py --username opsadmin --write-env
bash scripts/m2_prepare.sh                 # 从 .env 的 WEBHOOK_TOKEN 生成 Alertmanager token 文件（600）
docker compose up -d --build               # 9 个服务；首次拉取 prometheus/alertmanager 可能较慢
docker compose exec app python scripts/migrate.py   # 建表/记账：001_init.sql + 002_m2_notifications.sql
docker compose ps
curl -sS http://127.0.0.1:8080/healthz
curl -sS http://127.0.0.1:8080/readyz
DUTYFLOW_ADMIN_PASSWORD='<你刚设置的登录密码>' python3 scripts/smoke_m1.py
python3 scripts/smoke_m2.py               # 交互输入登录密码；约 2–4 分钟；输出 M2 SMOKE PASSED
```

若主机没有 `python3`，可在 app 容器内执行同一脚本（镜像已包含 `scripts/`）：`docker compose exec -e BASE_URL=http://127.0.0.1:8000 app python scripts/smoke_m1.py`（`smoke_m2.py` 需要访问宿主机 9102 触发延迟，建议在宿主机运行）。

**从 M1.5 升级（已有 `/opt/dutyflow` 与 `.env`）**：

```bash
cd /opt/dutyflow
git fetch origin main && git merge --ff-only origin/main
# 若 WEBHOOK_TOKEN 仍是占位值，先改：sed -i "s/^WEBHOOK_TOKEN=.*/WEBHOOK_TOKEN=$(openssl rand -hex 16)/" .env
bash scripts/m2_prepare.sh
docker compose up -d --build
docker compose exec app python scripts/migrate.py
docker compose restart nginx
python3 scripts/smoke_m2.py
```

> 若改了 `WEBHOOK_TOKEN`，或 alertmanager 启动早于 token 文件生成：`docker compose up -d --force-recreate app alertmanager && docker compose restart nginx`。完整步骤、排障、证据归档与回滚见 [docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md) 第 9 节。

**从 M1 旧版升级**：先按 [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md) 第 6 节设置管理员凭据，再按上面的 M1.5 → M2 步骤执行。

> **拉镜像超时**：不要只配阿里云 ACR 加速器（它只覆盖限定范围内的镜像，实测 `mysql:8.0` 可拉、`redis` / `nginx` / `rabbitmq` 报 `not found`）。需追加公共回退源 `https://docker.m.daocloud.io`、`https://docker.1ms.run`，完整步骤与原因见 [docs/DAY1.md](docs/DAY1.md) 2.3 与 [docs/evidence/M1-notes.md](docs/evidence/M1-notes.md)。

手动发一条模拟告警（连续执行两次，第二次应 `duplicate: true`）：

```bash
bash scripts/send_test_alert.sh
bash scripts/send_test_alert.sh
```

手动触发一次真实延迟告警（约 30–45s 后建单；45s 后自动恢复告警）：

```bash
python3 scripts/m2_trigger_latency.py --seconds 45 --latency-ms 900 --concurrency 4
```

> Windows 本机注意：`bash` 可能是 WSL，而 WSL 的 `127.0.0.1:8080` 与 Windows 不是同一网络命名空间（本机实测 WSL 里 8080 被另一个 demo 占用，会返回 404）。Windows 上请用 `.venv\Scripts\python.exe scripts\smoke_m1.py` 或 Git Bash；云端 Linux 无此问题。

### 5.2 本地 Windows 无 Docker（SQLite，仅调试界面与 API/状态机）

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
# 本机实测 pip 解析很慢，优先用 uv：
# & "$env:USERPROFILE\.local\bin\uv.exe" pip install --python .\.venv\Scripts\python.exe -r requirements-dev.txt
copy .env.example .env
# 编辑 .env：DATABASE_URL=sqlite:///./dev.db、DEDUPE_BACKEND=memory、SESSION_BACKEND=memory、
#           MESSAGING_BACKEND=memory、COOKIE_SECURE=false、WEBHOOK_TOKEN=dev-webhook-token-local
.\.venv\Scripts\python.exe scripts\set_admin_password.py --username opsadmin --write-env
.\.venv\Scripts\python.exe scripts\init_db.py
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 另开一个终端：
$env:BASE_URL='http://127.0.0.1:8000'
$env:DUTYFLOW_ADMIN_PASSWORD='<你刚设置的登录密码>'
.\.venv\Scripts\python.exe scripts\smoke_m1.py
.\.venv\Scripts\python.exe scripts\smoke_m2.py --skip-alert --skip-queue-check
```

说明：SQLite + `memory` 去重/会话/事件总线只用于无 Docker 时跑通界面与状态机；**Redis 去重与会话、MySQL 建表与迁移、Nginx 入口、Prometheus/Alertmanager 真实告警链路、RabbitMQ 通知必须在 Docker Compose 环境验收**（`smoke_m2.py` 默认模式会调用真实 `m2_trigger_latency.py` 并等待真实告警）。`scripts/set_admin_password.py` 交互输入密码（不回显）；也可用 `--generate` 生成一个强密码。

### 5.3 自动化测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 2026-12-23（M2）：39 passed, 1 warning（StarletteDeprecationWarning: httpx → httpx2，可忽略）
```

测试环境：SQLite 临时库 + 内存去重/会话/事件总线 + 测试 token；覆盖建单/去重、webhook 401、resolved-only 忽略、不同告警组建两单、审计篡改检测、health/ready、登录/登出、匿名拦截与 401、`next` 站内校验、旧 Cookie 重放、登录登出审计、404 页、安全头与 CSP、静态资源缓存，以及 M2 的状态机（ack/resolve/409/隐式确认/备注/actor 不可伪造/审计/事件）、告警恢复（更新告警、事件、审计、不自动关单、幂等）、通知消费幂等与坏消息处理、事件发布失败不影响业务、迁移脚本、演示服务接口与延迟注入。

## 6. API 速览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/webhooks/alertmanager` | Alertmanager webhook；`Authorization: Bearer <WEBHOOK_TOKEN>`；返回 `accepted` / `duplicate` / `ignored`，`alerts_resolved` 表示本次标记恢复的告警数；并发冲突 409 |
| GET | `/api/v1/incidents?limit=50` | 事故列表（按创建时间倒序，limit 1–200）；**需登录**，未登录 401 |
| GET | `/api/v1/incidents/{id}` | 事故详情：incident + alerts + events + audit；**需登录** |
| POST | `/api/v1/incidents/{id}/acknowledge` | 确认接手：`open → acknowledged`；可选 JSON body `{"note": "..."}`；冲突 409、不存在 404；**需登录** |
| POST | `/api/v1/incidents/{id}/resolve` | 标记恢复：`open/acknowledged → resolved`；可选 `note`；冲突 409、不存在 404；**需登录** |
| GET | `/api/v1/notifications?limit=50` | 通知记录（按 id 倒序，limit 1–100）；**需登录** |
| GET | `/api/v1/audit/verify` | 校验整条审计链；返回 `valid`、`entries`、`broken_at`、`reason`；**需登录** |
| POST | `/login` | 单用户登录（表单 `username`、`password`、`next`）；成功 303 + `Set-Cookie: dutyflow_session`，失败 401；公开 |
| GET | `/logout` | 注销：删除 Redis 会话 + 写 `auth.logout` 审计 + 清 Cookie；303 回 `/login` |
| GET | `/healthz` | 存活检查；公开 |
| GET | `/readyz` | 就绪检查：`database`、`dedupe`、`dedupe_backend`；异常返回 503；公开 |
| POST | `/incidents/{id}/acknowledge`、`/incidents/{id}/resolve` | 控制台表单入口（`note` 表单字段）；成功 303 回详情并带 `?notice=acked|resolved`，冲突带 `?notice=already_acknowledged|already_resolved`；未登录 303 到登录页 |
| GET | `/`、`/incidents/{id}` | 值班控制台与事故详情页；未登录 303 到 `/login?next=...` |
| GET | `/docs`、`/redoc`、`/openapi.json` | FastAPI 文档（公开；业务 API 本身仍受登录保护） |

内部端口（仅 `127.0.0.1`）：`market-query-svc` `:9102`（`/quote`、`/admin/latency`、`/metrics`、`/healthz`）、Prometheus `:9090`、Alertmanager `:9093`。

## 7. 数据模型（M1 + M2）

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `incidents` | `incident_no`、`title`、`severity`、`status`、`service`、`source_key`、`acknowledged_at`、`resolved_at`、时间戳 | 一次事故；`incident_no` 与 `source_key` 唯一；`status` 为 `open/acknowledged/resolved` |
| `alerts` | `incident_id`、`fingerprint`、`alertname`、`severity`、`status`、`labels_json`、`annotations_json`、`starts_at`、`ends_at` | 事故下的告警明细；`(incident_id, fingerprint)` 唯一；告警恢复时 `status=resolved`、写 `ends_at` |
| `incident_events` | `incident_id`、`event_type`、`actor`、`message`、`payload_json` | 时间线事件：`incident_created`、`alert_received`、`incident_acknowledged`、`incident_resolved`、`alert_resolved` |
| `audit_logs` | `incident_id`、`action`、`actor`、`payload_json`、`prev_hash`、`entry_hash`、`created_at` | 全局 hash chain；`entry_hash` 唯一；`incident_id` 可为 NULL（登录/登出） |
| `notifications` | `event_key`（唯一）、`event_type`、`incident_id`、`incident_no`、`channel`、`message`、`payload_json`、`created_at` | M2 通知消费者落库；`event_key=event_id` 幂等；`incident_id` FK `ON DELETE SET NULL` |
| `schema_migrations` | `version`、`applied_at` | M2 起由 `scripts/migrate.py` 维护的迁移记账表 |

DDL 见 [sql/001_init.sql](sql/001_init.sql) 与 [sql/002_m2_notifications.sql](sql/002_m2_notifications.sql)；ORM 模型见 [app/models.py](app/models.py)；迁移说明见 [docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md) 第 6 节。

## 8. 审计链

- 创世哈希：`0` × 64；
- 每条记录：`entry_hash = SHA256(prev_hash | action | actor | incident_id | canonical_json(payload) | created_at)`；
- `canonical_json` 使用 `sort_keys=True`、无多余空格、保留中文；
- `GET /api/v1/audit/verify` 从头复算，返回首个不一致记录的 `broken_at`；
- 动作：`incident.created`、`incident.acknowledged`、`incident.resolved`、`alert.resolved`、`auth.login`、`auth.logout`；
- 状态流转的「更新事故/告警 + 时间线 + 审计」在同一 DB 事务；MQ 事件在 commit 之后发布；
- 当前为单实例假设，追加时取最后一条并 flush；M4 引入执行器与并发审批前，改为数据库行锁/串行队列，避免链分叉。

## 9. 安全与合规

- 本仓库只使用**合成/演示数据**，不接入真实交易、不接入实习单位网络，不使用实习单位任何数据或截图；`market-query-svc` 行情为随机合成；
- `.env` 已被 `.gitignore` 忽略；公网部署前必须修改默认密码与 `WEBHOOK_TOKEN`；Alertmanager token 文件 `deploy/alertmanager/webhook_token` 由脚本派生、600 权限、已 gitignore；
- 单用户登录（M1.5）：PBKDF2-HMAC-SHA256（600,000 迭代）密码哈希、Redis 服务端会话、`HttpOnly; SameSite=Lax` Cookie、登录/登出写审计链；明文密码不入库、不进 Git；
- 操作者身份只取自登录会话；`X-Actor` 请求头被忽略（`smoke_m2.py` 含伪造头测试）；
- 当前公网为 `http://<IP>:8080`，`COOKIE_SECURE=false`；上 HTTPS 后改为 `true`；登录失败尚无速率限制/锁定，长期公网开放前建议在 Nginx 加 `limit_req` 或接入 WAF；
- MySQL/Redis/RabbitMQ/Prometheus/Alertmanager/market-query-svc 端口只绑定 `127.0.0.1`（compose 内），公网只暴露 Nginx 的 8080；Prometheus/Alertmanager 无鉴权，故严禁直接暴露公网；
- 审计链用于**篡改可发现**，不是防抵赖的法定存证；后续可加签名/外部时间戳；
- 多角色 RBAC、四眼审批与 CSRF 防护在 M3 实现；当前是单用户演示态，仍不应直接暴露在不可信公网。

## 10. 目录结构

```text
dutyflow/
├── app/                      # FastAPI 应用
│   ├── api/                  # health / webhooks / incidents / audit / notifications 路由
│   ├── services/             # alert_ingest（建单/去重/resolved）、incident_actions（状态机）
│   ├── workers/notifier.py   # RabbitMQ 通知消费者（幂等落库 + 模拟值班群）
│   ├── static/               # app.css / app.js / favicon.svg（无外链资源）
│   ├── auth.py               # PBKDF2 密码哈希、密码策略、next 站内校验
│   ├── sessions.py           # Redis / 内存服务端会话
│   ├── messaging.py          # 事件发布与 RabbitMQ 拓扑（Memory/RabbitMQ）
│   ├── webmeta.py            # 操作者/IP/UA 提取（不信任 X-Actor）
│   ├── audit.py              # 审计 hash chain
│   ├── dedupe.py             # Redis / 内存去重
│   ├── models.py / schemas.py / config.py / db.py / timeutil.py
│   └── main.py               # 登录/登出、鉴权中间件、控制台与处置表单路由
├── templates/                # Jinja2 页面（login / console_base / index / incident / error）
├── demo/market-query-svc/    # 合成行情演示服务（/quote /admin/latency /metrics）
├── deploy/
│   ├── nginx/dutyflow.conf
│   ├── prometheus/{prometheus.yml,alerts.yml}
│   └── alertmanager/{alertmanager.yml,README.md}
├── sql/                      # 001_init.sql / 002_m2_notifications.sql
├── scripts/                  # smoke_m1.py / smoke_m2.py / migrate.py / m2_prepare.sh / m2_trigger_latency.py / set_admin_password.py / send_test_alert.sh / init_db.py
├── tests/                    # pytest 测试（39 例）
├── docs/                     # DAY1 / ROADMAP / M1.5-AUTH-UI / M2-ALERT-ACTION / 证据目录
├── docker-compose.yml        # 9 服务一键环境
├── Dockerfile
└── requirements*.txt
```

## 11. 文档

- [docs/DAY1.md](docs/DAY1.md)：Day 1（2026-12-23）云主机采购、启动、验收、排障与回传清单；
- [docs/QA-M1.md](docs/QA-M1.md)：M1/M1.5 复盘问答——昨天真实踩过的坑与处理（采购、安全组、镜像源、GitHub、Nginx 502、登录/界面返工、本地验证）；
- [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md)：单用户登录、鉴权设计、界面重做、本地验收记录、云主机更新与回滚步骤；
- [docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md)：真实告警链路、演示服务与规则、状态机、事件总线与通知幂等、迁移、配置、本地验证、云主机部署验收、排障与回滚；
- [docs/ROADMAP.md](docs/ROADMAP.md)：完整目标架构、M1–M6 阶段拆分、验收、风险、技能与展示方式；
- [docs/evidence/](docs/evidence/)：截图、验收输出等证据（M1 起逐步积累）。

## 12. 路线图摘要

| 阶段 | 时间 | 目标 | 核心验收 |
| --- | --- | --- | --- |
| M1 | 12/23–12/24 | 告警→事故→Redis 去重→审计链（已完成云端验收） | `smoke_m1.py` 通过；控制台可见；审计链可验 |
| M1.5 | 12/23 | 单用户登录 + Redis 会话 + 登录/登出审计 + 值班台界面重做（已完成云端验收） | 未登录被拦；登录后可用；旧 Cookie 重放失效；`smoke_m1.py` 10 步通过；15 个测试通过 |
| M2 | 12/23–12/24 | 真实 Alertmanager + 演示服务 + ack/resolve + MQ 通知（已完成云端验收） | 真实告警自动建单；状态流转；告警恢复不自动关单；重复通知只落一条；`smoke_m2.py` 12/12 通过；39 个测试通过 |
| M3 | 1/1–1/12 | Runbook DSL + dry-run + 多角色 RBAC + 四眼审批 + 交易时段冻结 | 无审批不能执行；自审批被拒；冻结时段被拒；全程审计 |
| M4 | 1/13–1/27 | K8s/Nginx 执行器 + RBAC + 回滚 + 审计并发安全 | 一键回滚/维护页；执行后验证；失败回滚；审计链不分叉 |
| M5 | 1/28–2/7 | 事故回放 + 复盘生成 + 证据导出 | 从事件/审计还原时间线；导出复盘包；篡改可发现 |
| 缓冲 | 2/8–2/14 | 春节缓冲/收尾 | 只修不扩 |
| M6 | 2/15–2/20 | 云上最终部署、监控、演示视频、简历与面试 | 公网可演示；5–8 分钟视频；README/简历定稿 |

### 已知限制（M1 / M1.5 / M2）

- 单实例假设，审计链未做并发行锁（M4 解决）；
- 单用户登录已实现，但无登录失败限速/锁定、无 CSRF token、无多角色 RBAC（M3 扩展）；`/docs` 公开；
- Prometheus/Alertmanager 单实例、无 HA；仅 `HighLatency` 一条真实规则；TSDB 保留 3 天；二者无鉴权、仅绑定 `127.0.0.1`；
- 通知为「模拟值班群」：只落库 + 容器日志，不接真实钉钉/飞书/企业微信；无升级/值班表；
- 事件发布为 commit 后 best-effort，无 outbox（极端情况会丢通知，业务与审计不受影响）；消费者单实例，无死信队列；
- 告警恢复不自动关单（有意设计），事故 resolved 后不可重开；无「误报/忽略」分支；
- 未实现 K8s 执行（M4）；未做 Grafana/Loki 看板与日志聚合（M6 可选）；
- 无域名/HTTPS，先用 `http://<公网IP>:8080`（`COOKIE_SECURE=false`，上 HTTPS 后改 `true`）；
- Docker Compose 已在云主机实际运行并通过 M1、M1.5、M2 验收（M1.5 于 2026-12-23 更新到 `be53fa0`，见 [docs/evidence/M1.5-cloud-acceptance.md](docs/evidence/M1.5-cloud-acceptance.md)；M2 于 2026-12-24 更新到 `442ba72` 并通过 12 步 smoke，见 [docs/evidence/M2-cloud-acceptance.md](docs/evidence/M2-cloud-acceptance.md)）。
