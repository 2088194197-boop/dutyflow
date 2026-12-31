# DutyFlow 技术栈全景：框架、组件与自研边界

> 面向 2027-03 求职的「能讲清楚」底稿。截至 2026-12-30：首版到回放阶段均已云端验收，执行器与 k3s 已落地。
> 读法：第 1 节看全貌；第 2 节分清「框架 / 库 / 平台 / 自研」；第 3 节逐层细节；第 4 节三条链路串讲；第 5 节面试问法；第 6 节执行器与 K8s 相关技术；第 7 节学习顺序。

## 1. 全景：一个单体 + 三中间件 + 两告警组件 + 一个入口

DutyFlow **不是微服务**，也没有前端框架；控制面用 Docker Compose，执行面用单节点 k3s。它是一套刻意的「小而完整」结构：

```text
                    浏览器 / 运维人员 / Alertmanager webhook
                                   │  :8080（公网只开这一个业务端口）
                               ┌───▼────┐
                               │ Nginx  │  唯一入口：反向代理、X-Real-IP、keepalive
                               └───┬────┘
                                   │ app:8000
                 ┌─────────────────▼────────────────────┐
                 │ app（FastAPI + Jinja2，单进程 uvicorn） │
                 │ 页面 / 表单 / REST API / 鉴权中间件     │
                 └──┬──────────┬──────────┬─────────────┘
                    │          │          │
              MySQL 8.0     Redis 7    RabbitMQ 3.13
             13 张业务表 会话+去重  topic: dutyflow.events
                    │                     │
                    │              notifier（消费→幂等落库→模拟值班群日志）
                    │
       market-query-svc（演示行情，/metrics）← Prometheus（抓取+HighLatency 规则）
                                              └→ Alertmanager → webhook → Nginx → app

  执行面（单节点 k3s）：market-query-svc（NodePort 30002，仅内网）· market-entry（Nginx + reloader，NodePort 30080 公网入口）· executor（消费 execution_requested → rollout undo / Nginx 维护页 / 验证回滚）
```

云上实际：1 台阿里云 ECS（4C8G / 60G / 5M 按流量 / Rocky 9.8），Docker Compose 起 **9 个容器**：`app`、`notifier`、`market-query-svc`、`mysql`、`redis`、`rabbitmq`、`prometheus`、`alertmanager`、`nginx`；同一台机器上另有一个**单节点 k3s**（v1.37.4）运行 3 个工作负载：`market-query-svc`（NodePort 30002，仅内网）、`market-entry`（Nginx + reloader，NodePort 30080 公网入口）、`executor`（执行器）。对外只有 Nginx 的 `0.0.0.0:8080` 与 market-entry 的 `30080`；数据面 `mysql`/`redis` 绑 `10.0.2.1`（私网），其余可观测/中间件端口只绑 `127.0.0.1`；30002/3306/6379/6443 公网不可达。

## 2. 先分清四种东西（面试最容易混）

| 类别 | 是什么 | 本项目里的 |
| --- | --- | --- |
| **框架**（它调你） | 给你骨架，你往里填业务 | FastAPI（Web）、SQLAlchemy（ORM）、Pydantic（校验）、Jinja2（模板）、pytest（测试） |
| **客户端库**（你调它） | 封装协议，发请求/读响应 | redis-py、pika（RabbitMQ）、PyMySQL（MySQL 驱动）、httpx（测试客户端）、prometheus-client（埋点） |
| **平台/系统**（独立进程/基础设施） | 自己跑在容器或机器里 | MySQL、Redis、RabbitMQ、Prometheus、Alertmanager、Nginx、Docker/Compose、Linux、K8s（k3s 单节点） |
| **自研**（本项目代码） | 业务规则与编排，不用现成框架 | Runbook DSL、四眼审批状态机、交易时段冻结、审计哈希链、告警去重、通知幂等、会话/认证、迁移器、UI 设计系统、smoke/验收脚本 |

**没有用的**（别在简历/面试里说用了）：React/Vue、Webpack/Vite、npm 生产依赖、Alembic、Celery、Kafka、JWT/OAuth 库、Helm、Istio、Argo CD、Grafana/Loki、Vault/SealedSecrets、Terraform/Ansible、Prometheus Operator。CI 只用 GitHub Actions 跑测试与语法检查，没有自动部署。

## 3. 逐层讲清楚：是什么、在项目里干什么、为什么、边界

### 3.1 语言与运行时

| 技术 | 是什么 | 在 DutyFlow 里 | 为什么 / 边界 |
| --- | --- | --- | --- |
| **Python 3.11**（容器）/ 3.9 兼容脚本 | 唯一主力语言 | `app/` 全部业务；运维脚本兼容 Rocky 9 自带 3.9（`from __future__ import annotations`） | 只系统学过 Python；容器锁 3.11，宿主机脚本兼容 3.9 |
| **uvicorn[standard]** | ASGI 服务器，跑 FastAPI 的进程 | 容器 CMD：`uvicorn app.main:app --host 0.0.0.0 --port 8000` | 单进程、无 gunicorn 多 worker；页面/API 单实例假设（无内存限流）；执行器是独立进程；审计链靠 `audit_chain_state` 行锁串行化 |
| **asyncio / async 路由** | FastAPI 的异步模型 | 页面/表单路由多为 `async def`（要手工读表单 body）；API/查询路由多为同步 `def`（FastAPI 丢线程池） | SQLAlchemy 是同步驱动，低并发演示够用；这是取舍不是缺点，面试要能主动说出 |

### 3.2 Web 框架与界面

| 技术 | 是什么 | 在 DutyFlow 里 | 为什么 / 边界 |
| --- | --- | --- | --- |
| **FastAPI**（+ Starlette + Pydantic v2） | 用类型提示定义路由/请求/响应的 ASGI Web 框架；自带依赖注入、中间件、`/docs` | `app/main.py`（页面/表单/鉴权中间件/异常处理）+ `app/api/*.py`（8 个路由模块：health、webhooks、incidents、notifications、audit、runbooks、config、replay）；`app/schemas.py` 响应模型 | 类型提示=校验+文档；Python 生态；`/docs` 公开（登录外）用于演示 API；**登录/表单/会话不用第三方 auth 库**，全部自研可控 |
| **Jinja2** | 服务端模板引擎（HTML 里写变量/循环/宏） | `templates/`：`console_base.html`、`index.html`、`incident.html`、`runbooks.html`、`runbook_run.html`、`approvals.html`、`replay.html`、`replay_index.html`、`login.html`、`error.html`、`_icons.html`；自定义过滤器 `dt/dt_iso/dt_short/dt_time` | 服务端渲染：登录态/权限直接决定渲染什么，首屏快、无前后端分离复杂度；模板全部转义，CSP 禁止内联脚本/样式 |
| **原生 CSS**（无框架、无 CDN） | 手写设计系统『OPS LEDGER』 | `app/static/app.css`（约 8000 行：色彩/字体/间距 tokens、侧栏、表格、标签、卡片、登录分栏、移动端断点、reduced-motion） | 不引 Tailwind/Bootstrap/外链字体：离线可用、CSP 干净、**视觉差异化**（深墨绿+暖石纸+铜色，非 AI 模板风）；代价是 CSS 量大 |
| **原生 JavaScript**（无框架、无构建） | 浏览器端小交互 | `app/static/app.js`（约 400 行：15s 轮询对比刷新、事故筛选、整行点击、复制命令、密码显隐、危险按钮 confirm、回放播放器） | 3 个页面不值得上 React；CSP `script-src 'self'` 强制外链脚本；无 npm 生产依赖 |

### 3.3 数据层（MySQL + SQLAlchemy）

| 技术 | 是什么 | 在 DutyFlow 里 | 为什么 / 边界 |
| --- | --- | --- | --- |
| **MySQL 8.0**（InnoDB / utf8mb4） | 关系型数据库 | 13 张业务表：`incidents`、`alerts`、`incident_events`、`notifications`、`audit_logs`、`users`、`runbook_runs`、`runbook_approvals`、`freeze_overrides`、`runbook_run_steps`、`audit_chain_state`、`incident_postmortems`、`evidence_exports`；+ `schema_migrations` 记录迁移 | 事故/审批/审计要事务与唯一约束（`notifications.event_key` 唯一、`runbook_approvals(run_id, approver)` 唯一）；容器 `mysql:8.0`，数据在命名卷 `dutyflow_mysql_data` |
| **SQLAlchemy 2.0**（ORM） | Python 的 ORM/数据库工具包：模型类↔表、`select()`、`Session` 事务 | `app/models.py` 定义 13 个模型；`app/db.py` 建 `engine`/`SessionLocal`/`get_db()`（FastAPI 依赖注入，每请求一个 Session）；业务层用 `db.commit()/rollback()` 控事务 | ORM 让业务代码不拼字符串；关键并发兜底仍靠 DB 约束（唯一键、`SELECT ... FOR UPDATE` 在执行器审计链用）；测试用 SQLite 同套 ORM |
| **PyMySQL** | 纯 Python MySQL 驱动 | `DATABASE_URL=mysql+pymysql://...` | 不用 `mysqlclient`（要编译 C 扩展）；纯 Python 装起来省事 |
| **手写迁移** `scripts/migrate.py` + `sql/001..005` | 自己实现的迁移器：按文件名排序执行 `sql/*.sql`，把版本写进 `schema_migrations`；`--status` 查看；SQLite 下走 `create_all` | 云上 `docker compose exec app python scripts/migrate.py` → `001`–`005` 依次 applied | **不用 Alembic**：只有 5 个迁移、手写 SQL 可直接 DBA 审阅；代价是没有 autogenerate/回滚；`migrate.py` 逐语句执行（按 `;` 切分、去 `--` 注释） |
| **SQLite** | 单文件数据库 | 本地开发 `dev.db`、pytest 测试库、`scripts/init_db.py` | 本地/测试不依赖 Docker，`pytest` 秒级；SQLite 与 MySQL 的差异在测试里用同 ORM 规避；真实数据/并发以 MySQL 为准 |

### 3.4 缓存、会话与状态（Redis）

| 技术 | 是什么 | 在 DutyFlow 里 | 为什么 / 边界 |
| --- | --- | --- | --- |
| **Redis 7** + **redis-py** | 内存键值库，支持原子命令与 TTL | ① 告警去重：`SET key 1 NX EX 300`（`app/dedupe.py` 的 `claim()`）抢占 5 分钟告警组窗口，抢到才建单，DB 唯一约束/查重兜底；② 服务端会话：`dutyflow:session:<sid>` 存 `[username, password_fp]`，TTL 12h（`app/sessions.py`） | 去重要原子性+过期：Redis `SET NX EX` 比「先查 DB 再插」简单可靠；会话放 Redis 让登出/改密/停用即时失效；**Redis 挂了按未登录处理（fail closed）**，去重回落到 DB 兜底；执行器用 Redis 做运行锁（`dutyflow:executor:lock:<run_id>`）；限流未做 |

### 3.5 消息队列（RabbitMQ + pika）

| 技术 | 是什么 | 在 DutyFlow 里 | 为什么 / 边界 |
| --- | --- | --- | --- |
| **RabbitMQ 3.13**（management 镜像） | AMQP 消息代理 | 拓扑：topic exchange `dutyflow.events`；队列 `notifications`、`incident.events`；绑定 `incident.#`；发布 routing key = `event_type`（`incident.created/acknowledged/resolved`）（`app/messaging.py`） | 用 RabbitMQ 不用 Kafka：4C8G 小机器、消息量小、要的是「可靠投递+低运维」；management 插件方便看队列（`127.0.0.1:15672` 不公网） |
| **pika** | RabbitMQ 的 Python 客户端（AMQP 0-9-1） | ① app 内 `RabbitMQEventPublisher`：`emit_incident_event()` 在事故/状态事务提交后 **best-effort 发布**（发布失败只记日志，不影响主流程）；② `app/workers/notifier.py`：独立容器 `python -m app.workers.notifier`，阻塞消费 `notifications`，`basic_ack`/`basic_nack(requeue=True)`，断线重连 | 用独立 worker 而不是进程内线程：与 web 解耦、可单独重启；**幂等**：`notifications.event_key` 唯一 + `process_event()` 先查后插 + `IntegrityError` 兜底，重复投递只落一条；当前消费者是 at-least-once 语义 |

### 3.6 可观测与告警（Prometheus + Alertmanager）

| 技术 | 是什么 | 在 DutyFlow 里 | 为什么 / 边界 |
| --- | --- | --- | --- |
| **Prometheus 2.55** | 拉模式指标库 + PromQL + 告警规则评估 | 每 5s 抓两个 job：Compose 里的 `market-query-svc:9102/metrics` 与 k3s NodePort `10.0.2.1:30002/metrics`；规则 `HighLatency`：`histogram_quantile(0.99, sum(rate(http_request_duration_seconds_bucket{job=~"market-query-svc|market-query-k8s"}[30s])) by (le, release)) > 0.8`，`for: 15s`，标签 `severity=critical/service/team/release`；挂载 `deploy/prometheus/{prometheus.yml,alerts.yml}` | 真实告警链路替代首版的 curl 模拟；单机 TSDB、保留 3 天；无高可用/长期存储 |
| **Alertmanager 0.27** | 告警路由/分组/抑制/静默 + 通知发送 | 接收 Prometheus 告警；`group_by: [alertname, service, release]`、`group_wait 5s`、`group_interval 10s`、`repeat_interval 2m`；webhook 到 `http://nginx/api/v1/webhooks/alertmanager`，`send_resolved: true`；Bearer token 从只读挂载的 `/etc/alertmanager/webhook_token` 读取（`scripts/m2_prepare.sh` 由 `.env` 的 `WEBHOOK_TOKEN` 生成，600 权限） | 为什么要它：告警去重/分组/恢复通知（`alert.resolved`）是告警生命周期的一部分；容器以 `user: '0:0'` 运行才能读 600 文件（官方镜像默认 nobody） |
| **prometheus-client** | Python 指标埋点库 | 只用于演示服务 `demo/market-query-svc/app.py`：`Histogram` 记录 `/quote` 延迟，`/metrics` 暴露 `http_request_duration_seconds_*`；`/healthz` 与 `/admin/latency` 不计数 | 自埋点才能演示「注入延迟 → 指标升高 → 触发告警」；`scripts/m2_trigger_latency.py` 仅用标准库，通过 `POST /admin/latency?ms=900` 注入 + `/quote` 压测 |
| **notifier 的「模拟值班群」** | 自研通知消费者 | 消费事件 → 生成「【模拟值班群】…」消息 → 幂等写 `notifications` 表 + 打印到容器日志 | 不接真实 IM/短信/电话（避免额外账号与成本）；表+日志即证据；后续可换真实 webhook |
| **Grafana / Loki** | 可视化/日志聚合 | **未接入**（可选加分项） | 4C8G 预算与时间优先保主线；日志用 `docker compose logs` + app stdout |

### 3.7 入口与部署底座

| 技术 | 是什么 | 在 DutyFlow 里 | 为什么 / 边界 |
| --- | --- | --- | --- |
| **Nginx 1.27** | 反向代理 / Web 服务器 | `deploy/nginx/dutyflow.conf`：`upstream dutyflow_app { server app:8000; keepalive 16; }`，`proxy_pass`，透传 `Host / X-Real-IP / X-Forwarded-For / X-Forwarded-Proto`；`server_tokens off`；`client_max_body_size 2m`；`0.0.0.0:8080->80` | 唯一公网入口；app 进程 IP 变更（重建容器）后必须 `docker compose restart nginx`（upstream 启动时解析）；执行器已用 Nginx 维护页做止损动作（限流未做） |
| **Docker 29 + Compose v5** | 容器引擎 + 多容器编排（单机） | `docker-compose.yml` 9 服务、4 个命名卷（mysql/redis/prometheus/alertmanager）、healthcheck、`depends_on: condition: service_healthy`；app 与 demo 镜像 `python:3.11-slim`；notifier 复用 app 镜像不同 command | 单机一键起全套、环境一致；镜像不可变便于回滚；镜像源用 ACR 加速 + daocloud/1ms 回退（ACR 只覆盖部分镜像）；**执行面用 k3s，Compose 保留控制面与回退** |
| **配置**：`python-dotenv` + 环境变量 | 12-factor 配置 | `.env`（gitignored，600）由 Compose 注入；`.env.example` 是模板；`app/config.py` 用 frozen dataclass 集中读取 + 边界校验（`_clamp`），`get_settings()` 带 `lru_cache` | 不把密钥写进镜像/仓库；`ADMIN_PASSWORD_HASH` 只存 PBKDF2 哈希；k3s 侧已引入 ConfigMap/Secret |
| **Linux / 云底座** | 操作系统与云资源 | Rocky 9.8；`dnf` 装 Docker；`systemd` 管理 docker；firewalld 未启用（安全组负责）；阿里云安全组仅放行 22/8080；SSH + `scp`；公网 IP `47.106.37.90`；无域名/HTTPS（当前 HTTP，故 `COOKIE_SECURE=false`） | 运维基本功：端口、进程、卷、日志、安全组、SSH；**永不暴露 3306/6379/5672/15672/6443** |
| **Git / GitHub** | 版本控制与协作 | 本地 `main` ↔ `origin`（`ssh://git@ssh.github.com:443/2088194197-boop/dutyflow.git`，SSH over 443）；每阶段 commit + push；云上 `git fetch/merge` 更新 | 有 GitHub Actions（pytest 3.11/3.12、bash -n、py_compile），无自动部署；云上靠 `git fetch/merge` + smoke 脚本 + 无头浏览器截图验收；`.env`、`deploy/demo_users.txt`、`*.log`、`.preview/` 均 gitignore |

### 3.8 认证与安全（自研为主）

- **密码哈希**：标准库 `hashlib.pbkdf2_hmac('sha256', …, 600_000)` + 16 字节随机盐，存 `pbkdf2_sha256:<iter>:<salt_b64>:<hash_b64>`（`app/auth.py`）；不引 passlib/bcrypt；600k 迭代提高离线爆破成本。
- **会话**：随机 32 字节 `sid`（`secrets.token_urlsafe`）→ Redis `dutyflow:session:<sid>` 存 `[username, password_fp]`；Cookie `dutyflow_session`：`HttpOnly; SameSite=Lax; Path=/; Max-Age=43200`；登出删 key；改密/停用 → `password_fp` 变化/角色校验失败 → 旧会话失效（`app/sessions.py`）。
- **不用 JWT**：服务端会话能即时吊销、可存「当前角色」，不用管签名密钥轮换；代价是每次请求查一次 Redis（内网毫秒级）。
- **鉴权中间件**：`auth_and_security_middleware`（`app/main.py`）：公开白名单（`/login`、`/logout`、`/healthz`、`/readyz`、`/api/v1/webhooks/`、`/static/`、`/docs` 等）→ 其余解析会话；未登录页面 303 `/login?next=…`，API 返回 401；`next` 只允许站内路径（`safe_next` 防开放重定向）。
- **安全响应头**：CSP `default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'`、`X-Frame-Options: DENY`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: same-origin`、`Cache-Control: no-store`（静态资源 1h）；模板内联样式/脚本被禁止（图标用 SVG 宏）。
- **授权（RBAC）**：`users.role` ∈ requester/approver/admin + 环境管理员 `opsadmin`（来自 `.env`，不写 users 表）；`permissions_for(role)` 四类权限 operate/plan/approve/override；页面按角色渲染按钮 + API 二次校验（前端隐藏≠后端放行）。
- **已知未做**：CSRF token（靠 SameSite=Lax + 303 流缓解）、登录限速/锁定、HTTPS（无域名/证书）、Nginx 限流。审计链并发已加 `audit_chain_state` 行锁。

### 3.9 自研核心（项目真正的差异化）

| 自研模块 | 是什么 | 位置 | 关键设计 |
| --- | --- | --- | --- |
| **Runbook DSL** | YAML 声明式处置预案 | `runbooks/*.yaml` + `app/runbooks.py` | Pydantic 校验：前置条件（`service_in/alertname_in/incident_not_resolved`）、爆炸半径、步骤、验证、回滚；动作白名单（`k8s.get_rollout`、`k8s.rollout_undo`、`nginx.enable_maintenance`、`nginx.disable_maintenance`、`http.check`）；参数范围（namespace 仅 `dutyflow`、deployment/upstream 仅 `market-query-svc`、http URL 白名单）；加载时算 `sha256`，计划快照与漂移校验 |
| **计划/审批状态机** | planned → pending_approval → approved/rejected/expired → execution_requested | `app/services/runbook_workflow.py` | dry-run 只算不做；四眼：quorum 2、发起人/生成人不能审批、一人一票（唯一约束）、审批/执行窗口 30 分钟（惰性过期）、自审 403、重复投票 409；全程写时间线 + 审计链 |
| **交易时段冻结** | CST（UTC+8）周一至周五 09:15–11:30、13:00–15:00 为交易时段 | `app/services/change_window.py` | 破坏性预案默认冻结；提交审批需 `break-glass` 原因；执行时再次复核（`freeze_blocked`）；管理员可按日期 `force_frozen/force_open` 覆盖（`freeze_overrides`），覆盖本身写审计 |
| **审计哈希链** | 防篡改的追加式日志 | `app/audit.py` | 每条 `entry_hash = SHA256(prev_hash | action | actor | incident_id | canonical_json(payload) | created_at)`；`verify_audit_chain()` 从头复算并定位 `broken_at`；`/api/v1/audit/verify` 可随时校验（云端审计链 `valid`）；登录/审批/执行请求/冻结覆盖全部入链；单实例追加，`audit_chain_state` 单行 `SELECT ... FOR UPDATE` 行锁防并发分叉 |
| **告警去重** | 重复告警不重复建单 | `app/dedupe.py` + `app/services/alert_ingest.py` | Redis `SET NX EX 300` 抢 groupKey 窗口 → 抢到才建单；DB 唯一约束/查重兜底；重复告警返回 `duplicate` 并刷新 TTL；告警恢复只更新 `alerts.status/ends_at`，**不自动关单** |
| **通知幂等** | 同一事件只落一条通知 | `app/workers/notifier.py` + `notifications` 表 | `event_key` 唯一；先查后插 + `IntegrityError` 读回；消费者 ack/nack/requeue；发布失败不影响主流程 |
| **迁移器 / 账号脚本 / 验收脚本** | 运维自动化 | `scripts/` | `migrate.py`（001–005 + schema_migrations）、`seed_users.py`（固定/轮换/单账号）、`set_admin_password.py`、`validate_runbooks.py`、`m2_prepare.sh`/`m3_prepare.sh`、`m4_k3s_install.sh`/`m4_k8s_prepare.sh`、`smoke_m1`–`smoke_m5.py`（仅标准库，可云上直接跑）、`m2_trigger_latency.py`（注入延迟+压测）、`demo_reset.sh`/`demo_seed.py`、`backup_mysql.sh`/`restore_mysql.sh` |
| **界面设计系统** | 「不像 AI」的视觉 | `app/static/app.css` + 模板 | 深墨绿侧栏 + 暖石纸主区 + 铜色强调；发丝线、等宽数字、serif 斜体点缀；桌面/移动双形态；状态标签/空状态/动效；CSP 合规无外链 |

## 4. 三条链路串讲（把上面所有东西串起来）

### 4.1 登录（浏览器 → Nginx → FastAPI → MySQL/Redis）

1. `POST /login`（表单 urlencoded）→ Nginx → uvicorn → `login_submit`（`app/main.py`）手工读 body；
2. `authenticate()`（`app/services/users.py`）：查 `users` 表（或 `.env` 内置管理员）→ `verify_password()` 用 PBKDF2 重算比对（`hmac.compare_digest`）；
3. 成功 → `sessions.create()` 写 Redis `dutyflow:session:<sid>`（`[username, password_fp]`，TTL 12h）→ `append_audit(auth.login)` 写审计链 → `303 /` + `Set-Cookie: dutyflow_session=…; HttpOnly; SameSite=Lax`；
4. 之后每个请求：`auth_and_security_middleware` → 取 Cookie → Redis 查会话 → 再查 `users` 表核对角色/`is_active`/`password_fp` → `request.state.principal`；未登录页面 303 `/login?next=…`、API 401；响应统一加 CSP 等安全头；
5. `GET /logout`：删 Redis key + 写 `auth.logout` 审计 + 清 Cookie；旧 Cookie 重放立刻失效。

### 4.2 告警 → 事故 → 通知（真实链路）

1. `market-query-svc` 的 `/quote` 延迟被 `prometheus-client` 记入 Histogram；Prometheus 每 5s 抓 `/metrics`；
2. `HighLatency` 规则（P99 > 0.8s 持续 15s）触发 → 推给 Alertmanager；
3. Alertmanager 按 `alertname+service` 分组，POST `http://nginx/api/v1/webhooks/alertmanager`，带 Bearer token（`webhook_token` 文件）；
4. `app/api/webhooks.py` 校验 token（`hmac.compare_digest`）→ `ingest_alertmanager()`（`alert_ingest.py`）：`dedupe.claim()` 抢 Redis 窗口 → 抢到则事务内建 `incidents` + `alerts` + `incident_events` + 审计 `incident.created`；重复则返回 `duplicate`；仅 `resolved` 告警走「恢复」分支（更新告警状态、写 `alert.resolved` 审计/事件，事故不自动关）；
5. 事务提交后 `emit_incident_event()` 用 pika 发布到 `dutyflow.events`（routing key = `incident.created` 等）；发布失败只记日志；
6. `notifier` 容器消费 `notifications` 队列 → `process_event()` 幂等写 `notifications` 表 + 打印「【模拟值班群】…」；
7. 控制台读取 `incidents` 等表渲染；值班员在详情页「确认接手 / 标记恢复」→ `acknowledge_incident()/resolve_incident()` 事务更新状态、写事件/审计、发布 MQ。

### 4.3 Runbook 四眼审批（审批与冻结）

1. 值班员在事故详情页选预案 → `POST /incidents/{id}/runbooks/{name}/plan` → `plan_run()`：校验前置条件、生成 dry-run 计划、预案快照 + `sha256`、状态 `planned`、写审计 `runbook.planned`；
2. 提交审批 → `request_approval()`：校验状态/预案漂移/冻结（破坏性+交易时段+无 break-glass 原因 → 409 `break_glass_reason_required`）；进入 `pending_approval`，写 `approval.requested`；
3. 审批人 A/B → `approve_run()`：校验角色、不能自审、未重复投票、窗口未过期；写 `runbook_approvals` + `approval.approved`；达到 quorum 2 → `approved`；
4. 值班员请求执行 → `execute_run()`：校验 `approved`、窗口、冻结复核、dry-run 快照未漂移；进入 `execution_requested`；**到此为止（真实动作由执行器完成）**；
5. 管理员在 `/approvals` 写/清冻结覆盖 → `set_override()/clear_override()` + 审计 `config.change_window_override/clear`；
6. 每一步都追加 `audit_logs`（哈希链）与 `incident_events`/`runbook_runs` 时间线；`/api/v1/audit/verify` 一键复算整条链。

## 5. 面试怎么讲：每样技术准备「是什么 + 为什么选 + 边界」

| 技术 | 必答要点 | 常见追问 |
| --- | --- | --- |
| FastAPI | 路由/依赖注入/中间件/类型校验；一次请求从 Nginx 到响应的路径 | 为什么不用 Flask/Django？同步 vs async 取舍？ |
| MySQL + SQLAlchemy | 事务边界、唯一约束兜底、索引、13 张表关系 | 为什么去重既用 Redis 又用 DB？审计链怎么防篡改？ |
| Redis | `SET NX EX` 原子性；会话 TTL 与吊销；fail closed | Redis 挂了会怎样？会话和 JWT 的取舍？ |
| RabbitMQ | topic exchange、队列/绑定、ack/requeue、幂等消费 | 为什么不用 Kafka？消息重复/丢失怎么办？ |
| Prometheus/Alertmanager | 拉模型、PromQL 基础、`for`、分组/恢复通知 | 为什么用 histogram_quantile？告警恢复为什么不自动关单？ |
| Docker/Compose | 镜像/容器/卷/网络/healthcheck；数据面只绑 127.0.0.1 | 为什么迁移前必须 rebuild？nginx 为何要 restart？ |
| Nginx | 反代、upstream keepalive、真实 IP 透传 | 为什么 app 不直接暴露？执行器维护页怎么做？ |
| 自研 DSL/审批/冻结/审计链 | 为什么用白名单+参数约束；自审/一人一票/窗口/幂等；hash chain 复算 | 怎么防并发审计分叉？break-glass 怎么防止被滥用？ |

## 6. 执行器与 K8s 相关技术（已落地）

- **Kubernetes**（云上单机 k3s 已落地；本地 3 台 Rocky kubeadm 先验 manifests）：Deployment / Service / ConfigMap / Secret / ServiceAccount / Role / RoleBinding / Namespace / `kubectl rollout` / `kubectl get/describe/logs`；镜像本地导入（`docker save` → `k3s ctr images import`）；Nginx 维护页通过 ConfigMap `market-entry-conf` + reloader 切换；
- **执行器 executor**：k3s 里的独立 Deployment `executor`（镜像 `dutyflow-app:local`，入口 `python -m app.executors.worker --loop`）消费 `execution_requested` 计划 → 调 `kubectl rollout undo` 或改 Nginx ConfigMap/维护页 → 跑 `http.check` 验证 → 回写执行步骤/结果/审计；Redis 运行锁（`dutyflow:executor:lock:<run_id>`）；验证失败自动回滚并打开维护页；
- **审计链并发加固**：`audit_chain_state` 单行 + `SELECT ... FOR UPDATE`（`append_audit` 包在事务里），并发压测校验不分叉；
- **K8s RBAC**：执行器 ServiceAccount `dutyflow-executor` 只能操作 `dutyflow` namespace 的 `market-query-svc` Deployment、该 namespace 的 `market-entry-conf` ConfigMap、pods 只读等（最小权限，爆炸半径）；
- **保留在 Compose**：MySQL/Redis/RabbitMQ、观测（Prometheus/Alertmanager）、`app`/`nginx` 控制面、演示版 `market-query-svc`；只有执行面（`market-query-svc`、`market-entry`、`executor`）进 k3s，避免 StatefulSet 增加复杂度；
- **仍不引入**：Helm、Istio、Argo CD、Prometheus Operator（保持裸 YAML + kubectl，能讲清每个对象）。

## 7. 学习顺序（结合「只系统学过 Python」）

先能「在代码里指出每一层」，再补原理；不要一上来啃 K8s。

1. **Python 语法补口**：类/异常/装饰器/上下文管理器/类型标注/`async/await` 基础——看 `app/config.py`、`app/schemas.py`、`app/auth.py`；
2. **FastAPI 一次请求**：读 `app/main.py` 的 `auth_and_security_middleware` → `console()` → `templates/index.html`；再看 `app/api/incidents.py` + `app/schemas.py`；
3. **数据库与 ORM**：读 `app/models.py`（13 张表）→ `app/db.py`（Session）→ `app/services/incident_actions.py`（事务 + 审计 + 事件）；打开 `sql/001..005` 对照；
4. **Redis**：`app/dedupe.py`（`SET NX EX`）→ `app/sessions.py`（会话）；试着手工 `redis-cli` 看 key；
5. **RabbitMQ**：`app/messaging.py`（拓扑/发布）→ `app/workers/notifier.py`（消费/幂等/ack）→ 本地 `--skip-alert` 跑 `smoke_m2.py` 观察 `notifications` 表；
6. **Prometheus/Alertmanager**：`deploy/prometheus/*.yml`、`deploy/alertmanager/alertmanager.yml`、`demo/market-query-svc/app.py`（`Histogram`）、`scripts/m2_trigger_latency.py`；
7. **自研核心**：`app/runbooks.py`（DSL 校验）→ `app/services/runbook_workflow.py`（状态机/四眼/冻结）→ `app/audit.py`（哈希链）；对照 `docs/RUNBOOK-APPROVAL.md`；
8. **Docker/Compose/Nginx**：`docker-compose.yml`、`Dockerfile`、`deploy/nginx/dutyflow.conf`；练 `docker compose ps/logs/exec`；理解为什么 `restart nginx`；
9. **执行器与 K8s**：Pod/Deployment/Service/ConfigMap/Secret/RBAC/rollout undo；对照 `deploy/k8s/*.yaml` 与 `app/executors/` 读一遍执行器；可先在本地 3 台 kubeadm 上复现。

### 速记版（简历/自我介绍 30 秒）

> DutyFlow 是一个 Python/FastAPI 单体 + MySQL/Redis/RabbitMQ + Prometheus/Alertmanager + Nginx 的应急值班平台，用 Docker Compose 部署在阿里云 1 台 4C8G 上；前端是 Jinja2 服务端渲染 + 原生 CSS/JS；核心自研是 Runbook DSL、四眼审批与交易时段冻结状态机、SHA-256 审计哈希链、Redis 去重与 MQ 幂等通知；控制面留在 Docker Compose，执行面（演示行情、Nginx 维护入口、执行器）跑在单节点 k3s 上，用 RBAC 限定爆炸半径。
