# DutyFlow

> **面向金融值班的可执行 Runbook 与应急审计平台**
> 告警不是终点：从「告警 → 建单 → 定级 → 双人审批 → K8s/Nginx 止损 → 验证 → 证据链 → 回放复盘」，把值班处置变成可审计、可回滚、可演练的工程流程。

当前状态：**M1「告警 → 事故 → 去重 → 审计链」最小闭环已完成并云端验收；M1.5 已加入单用户登录、Redis 服务端会话、登录/登出审计与值班台界面重做（2026-12-23，本地测试与浏览器验收通过，并已在云主机更新与验收，记录见 [docs/evidence/M1.5-cloud-acceptance.md](docs/evidence/M1.5-cloud-acceptance.md)，步骤见 [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md)）**。M1 已在阿里云 ECS（Rocky Linux 9.8 / 4C8G）用 Docker Compose 完成验收：5 个服务启动（MySQL / Redis / RabbitMQ 为 healthy），建单成功、重复告警去重、审计链校验通过。验收记录见 [docs/DAY1.md](docs/DAY1.md)，可复核证据见 [docs/evidence/](docs/evidence/)。完整目标架构、M2–M6 里程碑与验收标准见 [docs/ROADMAP.md](docs/ROADMAP.md)。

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

## 3. 当前已实现（M1 + M1.5）

- Alertmanager webhook 接入：`POST /api/v1/webhooks/alertmanager`，Bearer token 鉴权；
- 告警去重：先查 MySQL `source_key`，再用 Redis `SET NX EX` 抢锁；重复告警返回 `duplicate: true`，不重复建单；并发重复返回 `409 + Retry-After`；
- 事故自动建单：`INC-YYYYMMDD-<6hex>`，按 critical > warning > info 定级，记录服务、摘要、告警指纹；
- 时间线：`incident_created` / `alert_received` 事件；
- 审计链：`incident.created` 等动作追加 SHA-256 hash chain，`GET /api/v1/audit/verify` 全链校验并定位首个异常记录；
- 控制台（M1.5 重做）：事故值班台、事故详情（告警明细、处置时间线、审计链存证）、审计链侧栏、服务分布、值班备忘、空状态与 404 页；15 秒快照轮询，发现变化才刷新；
- 单用户登录（M1.5）：`opsadmin` 单账号 + PBKDF2-HMAC-SHA256（600k 迭代）密码哈希；Redis 服务端会话 + `HttpOnly; SameSite=Lax` Cookie；未登录页面 303 到 `/login`、API 返回 401；登录/登出写入审计链；登录页与全部页面统一「Ops Ledger」设计语言，移动端卡片式布局；
- 健康检查：`/healthz`、`/readyz`（数据库 + 去重存储）；
- 验收脚本：`scripts/smoke_m1.py` 端到端 10 步检查（含匿名拦截、错误密码、登录、登出后旧 Cookie 失效）；`scripts/send_test_alert.sh` 模拟告警；`scripts/set_admin_password.py` 生成/重置登录密码。

> 尚未实现（按路线图推进）：真实 Alertmanager/Prometheus 接入、ack/resolve 状态机、多角色 RBAC、Runbook DSL、四眼审批、K8s/Nginx 真实执行、回放复盘、K8s 部署。

## 4. 架构

### 4.1 M1 实际运行架构（Docker Compose）

```text
  curl / 浏览器 / Alertmanager
            │
            ▼  :8080
     ┌─────────────┐
     │    Nginx     │  统一入口（登录页 / 控制台 / API / webhook）；后续做灰度、限流、维护页降级
     └──────┬──────┘
            │ :8000 (仅内网 expose，不直接暴露宿主机)
     ┌──────▼──────────────────────────────┐
     │  FastAPI app (DutyFlow)             │
     │  auth / webhook / incidents / audit / UI │
     └───┬──────────┬───────────┬──────────┘
         │          │           │
     ┌───▼───┐  ┌───▼───┐   ┌───▼─────┐
     │ MySQL │  │ Redis │   │RabbitMQ │
     │ 8.0   │  │ 7     │   │3.13     │
     └───────┘  └───────┘   └─────────┘
     事故/告警/  会话/去重/   事件总线
     时间线/审计  锁/状态      (M2 接入)
```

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

### 4.3 组件分工（M1 已用 / 目标阶段）

| 组件 | 在系统中的职责 | M1 状态 | 目标里程碑 |
| --- | --- | --- | --- |
| **Nginx** | 统一入口、反向代理、后续灰度/限流/维护页降级；执行器可通过改配置实现「维护页止损」 | 已作为唯一入口（8080→app:8000） | M4 增加维护页/限流动作，部署进 K8s |
| **MySQL 8.0** | 事故、告警、时间线、审计链（含登录/登出记录）、Runbook 运行记录、审批记录等强一致数据 | 已建 4 表并接入 | M2/M3/M4 扩表；M4 审计链改行锁串行 |
| **Redis 7** | 单用户会话（`dutyflow:session:<sid>`）、告警去重（SET NX EX）、并发控制、幂等键、状态缓存、限流 | 已用于去重 + 会话 | M2 状态锁、M3 审批/执行幂等、M4 运行锁 |
| **RabbitMQ** | 事件总线：事故事件、通知、异步消费者；比 Kafka 更省资源，适合 4C8G | 已随 compose 启动，M1 未接业务 | M2 接入事件与通知消费者 |
| **Docker / Compose** | 本地与云端 M1–M3 的一键部署、镜像构建、环境一致性 | 已提供 Dockerfile + compose | M4 镜像构建并导入 K8s；Compose 保留为回退方案 |
| **Kubernetes** | 运行 DutyFlow、演示行情服务、Nginx；ServiceAccount + RBAC 限定执行器只能操作指定资源；rollout undo / scale 等真实止损动作 | 未开始 | M4（云上 k3s 公网演示 + 本地 3 节点 kubeadm 验证） |
| **Prometheus + Alertmanager** | 采集演示服务指标、触发 `HighLatency` 告警并回调 DutyFlow | 未开始 | M2 真实告警接入 |
| **Grafana / Loki** | 看板与日志聚合，辅助演示与排障 | 未开始 | M6 可选（时间不够可砍） |
| **ConfigMap / Nacos** | 配置与 Runbook 参数、交易时段、告警阈值；K8s 内用 ConfigMap，Nacos 为可选扩展 | 暂用 `.env` 与代码内配置 | M4 用 ConfigMap/Secret；Nacos 可选 |
| **Vault / SealedSecrets** | 生产密钥管理；M1 用 `.env`，不进 Git | 未开始 | M6 安全加固可选；至少 Secrets 不入库 |

> M1.5 的登录没有引入额外组件：`app/auth.py`（PBKDF2 哈希与 `next` 校验）、`app/sessions.py`（Redis/内存会话存储）与 `app/main.py` 中间件完成；Redis 不可用时按未登录处理（fail closed）。

## 5. 快速开始

### 5.1 云主机 / 任意带 Docker 的 Linux（推荐，M1 正式验收路径）

前置：Linux（Rocky 9 / Ubuntu 22.04+），4C8G 推荐（最低 2C4G 较紧），已装 Docker 与 Compose v2；安全组只放行 22、8080（以及后续需要的 80/443），**不要放行 3306 / 6379 / 5672 / 15672**。

```bash
git clone <你的 dutyflow 仓库地址> dutyflow
cd dutyflow
cp .env.example .env
# 编辑 .env：至少改 WEBHOOK_TOKEN、MYSQL_ROOT_PASSWORD、MYSQL_PASSWORD、RABBITMQ_PASSWORD
# 密码只用字母数字，避免 URL 转义问题
# 生成单用户登录凭据（写 ADMIN_USERNAME / ADMIN_PASSWORD_HASH，提示输入密码；不写明文）
python3 scripts/set_admin_password.py --username opsadmin --write-env
docker compose up -d --build
docker compose ps
curl -sS http://127.0.0.1:8080/healthz
curl -sS http://127.0.0.1:8080/readyz
DUTYFLOW_ADMIN_PASSWORD='<你刚设置的登录密码>' python3 scripts/smoke_m1.py
```

若主机没有 `python3`，可在 app 容器内执行同一脚本（镜像已包含 `scripts/`）：

```bash
docker compose exec -e BASE_URL=http://127.0.0.1:8000 app python scripts/smoke_m1.py
```

验收通过会看到 10 步输出并以 `M1 SMOKE PASSED` 结束。浏览器打开 `http://<公网IP>:8080` 会先跳到登录页，用 `opsadmin` + 密码登录后进入值班台。

> 从 M1 旧版升级（已有 `/opt/dutyflow` 与 `.env`）：拉取新代码后执行 `printf '%s' '<登录密码>' | python3 scripts/set_admin_password.py --password-stdin --username opsadmin --write-env`，再 `docker compose up -d --build && docker compose restart nginx`；完整步骤、回滚与验收清单见 [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md) 第 6 节。

> 国内 ECS 拉 Docker Hub 超时：不要只配阿里云 ACR 加速器（它只覆盖限定范围内的镜像，实测 `mysql:8.0` 可拉、`redis` / `nginx` / `rabbitmq` 报 `not found`）。需追加公共回退源 `https://docker.m.daocloud.io`、`https://docker.1ms.run`，完整步骤与原因见 [docs/DAY1.md](docs/DAY1.md) 2.3 与 [docs/evidence/M1-notes.md](docs/evidence/M1-notes.md)。

手动发一条模拟告警（连续执行两次，第二次应 `duplicate: true`）：

```bash
bash scripts/send_test_alert.sh
bash scripts/send_test_alert.sh
```

> Windows 本机注意：`bash` 可能是 WSL，而 WSL 的 `127.0.0.1:8080` 与 Windows 不是同一网络命名空间（本机实测 WSL 里 8080 被另一个 demo 占用，会返回 404）。Windows 上请用 `.venv\Scripts\python.exe scripts\smoke_m1.py` 或 Git Bash；云端 Linux 无此问题。

### 5.2 本地 Windows 无 Docker（SQLite，仅调试界面与 API）

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
# 本机实测 pip 解析很慢，优先用 uv：
# & "$env:USERPROFILE\.local\bin\uv.exe" pip install --python .\.venv\Scripts\python.exe -r requirements-dev.txt
copy .env.example .env
# 编辑 .env：DATABASE_URL=sqlite:///./dev.db、DEDUPE_BACKEND=memory、SESSION_BACKEND=memory、
#           COOKIE_SECURE=false、WEBHOOK_TOKEN=dev-webhook-token-local（本地只需这些）
.\.venv\Scripts\python.exe scripts\set_admin_password.py --username opsadmin --write-env
.\.venv\Scripts\python.exe scripts\init_db.py
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 另开一个终端：
$env:BASE_URL='http://127.0.0.1:8000'
$env:DUTYFLOW_ADMIN_PASSWORD='<你刚设置的登录密码>'
.\.venv\Scripts\python.exe scripts\smoke_m1.py
```

说明：SQLite + `memory` 去重/会话只用于无 Docker 时跑通界面与业务逻辑；**Redis 去重与会话、MySQL 建表、Nginx 入口必须在 Docker Compose 环境验收**。`scripts/set_admin_password.py` 交互输入密码（不回显）；也可用 `--generate` 生成一个强密码。

### 5.3 自动化测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 2026-12-23（M1.5）：15 passed, 1 warning（StarletteDeprecationWarning: httpx → httpx2，可忽略）
```

测试环境：SQLite 临时库 + 内存去重 + 内存会话 + 测试 token；覆盖建单/去重、webhook 401、resolved-only 忽略、不同告警组建两单、审计篡改检测、health/ready，以及登录/登出、匿名拦截与 401、`next` 站内校验、旧 Cookie 重放、登录登出审计、404 页、安全头与 CSP、静态资源缓存。

## 6. API 速览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/webhooks/alertmanager` | Alertmanager webhook；`Authorization: Bearer <WEBHOOK_TOKEN>`；返回 `accepted` / `duplicate` / `ignored`，并发冲突 409 |
| GET | `/api/v1/incidents?limit=50` | 事故列表（按创建时间倒序，limit 1–200）；**需登录**，未登录 401 |
| GET | `/api/v1/incidents/{id}` | 事故详情：incident + alerts + events + audit；**需登录** |
| GET | `/api/v1/audit/verify` | 校验整条审计链；返回 `valid`、`entries`、`broken_at`、`reason`；**需登录**（M1 时为公开） |
| POST | `/login` | 单用户登录（表单 `username`、`password`、`next`）；成功 303 + `Set-Cookie: dutyflow_session`，失败 401；公开 |
| GET | `/logout` | 注销：删除 Redis 会话 + 写 `auth.logout` 审计 + 清 Cookie；303 回 `/login` |
| GET | `/healthz` | 存活检查；公开 |
| GET | `/readyz` | 就绪检查：`database`、`dedupe`、`dedupe_backend`；异常返回 503；公开 |
| GET | `/`、`/incidents/{id}` | 值班控制台与事故详情页；未登录 303 到 `/login?next=...` |
| GET | `/docs`、`/redoc`、`/openapi.json` | FastAPI 文档（公开；业务 API 本身仍受登录保护） |

## 7. 数据模型（M1）

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `incidents` | `incident_no`、`title`、`severity`、`status`、`service`、`source_key`、时间戳 | 一次事故；`incident_no` 与 `source_key` 唯一 |
| `alerts` | `incident_id`、`fingerprint`、`alertname`、`severity`、`labels_json`、`annotations_json`、`starts_at`、`ends_at` | 事故下的告警明细；`(incident_id, fingerprint)` 唯一 |
| `incident_events` | `incident_id`、`event_type`、`actor`、`message`、`payload_json` | 时间线事件 |
| `audit_logs` | `incident_id`、`action`、`actor`、`payload_json`、`prev_hash`、`entry_hash`、`created_at` | 全局 hash chain；`entry_hash` 唯一 |

DDL 见 [sql/001_init.sql](sql/001_init.sql)；ORM 模型见 [app/models.py](app/models.py)。

## 8. 审计链

- 创世哈希：`0` × 64；
- 每条记录：`entry_hash = SHA256(prev_hash | action | actor | incident_id | canonical_json(payload) | created_at)`；
- `canonical_json` 使用 `sort_keys=True`、无多余空格、保留中文；
- `GET /api/v1/audit/verify` 从头复算，返回首个不一致记录的 `broken_at`；
- M1 为单实例假设，追加时取最后一条并 flush；M4 引入执行器与并发审批前，改为数据库行锁/串行队列，避免链分叉。

## 9. 安全与合规

- 本仓库只使用**合成/演示数据**，不接入真实交易、不接入实习单位网络，不使用实习单位任何数据或截图；
- `.env` 已被 `.gitignore` 忽略；公网部署前必须修改默认密码与 `WEBHOOK_TOKEN`；
- 单用户登录已实现（M1.5）：PBKDF2-HMAC-SHA256（600,000 迭代）密码哈希、Redis 服务端会话、`HttpOnly; SameSite=Lax` Cookie、登录/登出写审计链；明文密码不入库、不进 Git；`scripts/set_admin_password.py` 负责生成/重置；
- 当前公网为 `http://<IP>:8080`，`COOKIE_SECURE=false`；上 HTTPS 后改为 `true`；登录失败尚无速率限制/锁定，长期公网开放前建议在 Nginx 加 `limit_req` 或接入 WAF；
- MySQL/Redis/RabbitMQ 端口只绑定 `127.0.0.1`（compose 内），公网只暴露 Nginx 的 8080；
- 审计链用于**篡改可发现**，不是防抵赖的法定存证；后续可加签名/外部时间戳；
- 多角色 RBAC、四眼审批与 CSRF 防护在 M3 实现；当前是单用户演示态，仍不应直接暴露在不可信公网。

## 10. 目录结构

```text
dutyflow/
├── app/                      # FastAPI 应用
│   ├── api/                  # health / webhooks / incidents / audit 路由
│   ├── services/             # alert_ingest 告警接入与建单
│   ├── static/               # app.css / app.js / favicon.svg（无外链资源）
│   ├── auth.py               # PBKDF2 密码哈希、密码策略、next 站内校验
│   ├── sessions.py           # Redis / 内存服务端会话
│   ├── audit.py              # 审计 hash chain
│   ├── dedupe.py             # Redis / 内存去重
│   ├── models.py             # SQLAlchemy 模型
│   ├── schemas.py            # Pydantic 模型
│   ├── config.py             # 环境变量配置
│   ├── db.py                 # engine / session
│   ├── timeutil.py           # naive UTC 工具
│   └── main.py               # 登录/登出、鉴权中间件、控制台路由与 app 装配
├── templates/                # Jinja2 页面（login / console_base / index / incident / error）
├── sql/001_init.sql          # MySQL 初始化 DDL
├── deploy/nginx/dutyflow.conf
├── scripts/                  # send_test_alert.sh / smoke_m1.py / init_db.py / set_admin_password.py
├── tests/                    # pytest 测试
├── docs/                     # DAY1 / ROADMAP / M1.5-AUTH-UI / 证据目录
├── docker-compose.yml        # M1 一键环境
├── Dockerfile
└── requirements*.txt
```

## 11. 文档

- [docs/DAY1.md](docs/DAY1.md)：Day 1（2026-12-23）云主机采购、启动、验收、排障与回传清单；
- [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md)：单用户登录、鉴权设计、界面重做、本地验收记录、云主机更新与回滚步骤；
- [docs/ROADMAP.md](docs/ROADMAP.md)：完整目标架构、M1–M6 阶段拆分、验收、风险、技能与展示方式；
- [docs/evidence/](docs/evidence/)：截图、验收输出等证据（M1 起逐步积累）。

## 12. 路线图摘要

| 阶段 | 时间 | 目标 | 核心验收 |
| --- | --- | --- | --- |
| M1 | 12/23–12/24 | 告警→事故→Redis 去重→审计链（已完成云端验收） | `smoke_m1.py` 通过；控制台可见；审计链可验 |
| M1.5 | 12/23 | 单用户登录 + Redis 会话 + 登录/登出审计 + 值班台界面重做 | 未登录被拦；登录后可用；旧 Cookie 重放失效；`smoke_m1.py` 10 步通过；15 个测试通过 |
| M2 | 12/25–12/31 | 真实 Alertmanager + 演示服务 + ack/resolve + MQ 通知 | 真实告警自动建单；状态流转；重复告警不重复通知 |
| M3 | 1/1–1/12 | Runbook DSL + dry-run + 多角色 RBAC + 四眼审批 + 交易时段冻结 | 无审批不能执行；自审批被拒；冻结时段被拒；全程审计 |
| M4 | 1/13–1/27 | K8s/Nginx 执行器 + RBAC + 回滚 + 审计并发安全 | 一键回滚/维护页；执行后验证；失败回滚；审计链不分叉 |
| M5 | 1/28–2/7 | 事故回放 + 复盘生成 + 证据导出 | 从事件/审计还原时间线；导出复盘包；篡改可发现 |
| 缓冲 | 2/8–2/14 | 春节缓冲/收尾 | 只修不扩 |
| M6 | 2/15–2/20 | 云上最终部署、监控、演示视频、简历与面试 | 公网可演示；5–8 分钟视频；README/简历定稿 |

### 已知限制（M1 / M1.5）

- 单实例假设，审计链未做并发行锁（M4 解决）；
- 单用户登录已实现，但无登录失败限速/锁定、无 CSRF token、无多角色 RBAC（M3 扩展）；`/docs` 公开；
- RabbitMQ 已启动但 M1 未接业务（M2 接入）；
- Docker Compose 已在云主机实际运行并通过 M1 与 M1.5 验收（M1.5 于 2026-12-23 更新到 `be53fa0`，见 [docs/evidence/M1.5-cloud-acceptance.md](docs/evidence/M1.5-cloud-acceptance.md)）；
- 未接入真实 Prometheus/Alertmanager（M2）；未实现 K8s 执行（M4）；
- 无域名/HTTPS，先用 `http://<公网IP>:8080`（`COOKIE_SECURE=false`，上 HTTPS 后改 `true`）。
