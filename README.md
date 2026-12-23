# DutyFlow

> **面向金融值班的可执行 Runbook 与应急审计平台**
> 告警不是终点：从「告警 → 建单 → 定级 → 双人审批 → K8s/Nginx 止损 → 验证 → 证据链 → 回放复盘」，把值班处置变成可审计、可回滚、可演练的工程流程。

当前状态：**M1「告警 → 事故 → 去重 → 审计链」最小闭环已完成，并已于 2026-12-23 在阿里云 ECS（Rocky Linux 9.8 / 4C8G）用 Docker Compose 完成云端验收**：5 个服务已启动（MySQL / Redis / RabbitMQ 为 healthy），`smoke_m1.py` 建单成功，重复告警被去重（仅 1 条事故、1 条告警），审计链校验通过。验收记录见 [docs/DAY1.md](docs/DAY1.md)，可复核证据见 [docs/evidence/](docs/evidence/)。完整目标架构、M2–M6 里程碑与验收标准见 [docs/ROADMAP.md](docs/ROADMAP.md)。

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

## 3. 当前已实现（M1）

- Alertmanager webhook 接入：`POST /api/v1/webhooks/alertmanager`，Bearer token 鉴权；
- 告警去重：先查 MySQL `source_key`，再用 Redis `SET NX EX` 抢锁；重复告警返回 `duplicate: true`，不重复建单；并发重复返回 `409 + Retry-After`；
- 事故自动建单：`INC-YYYYMMDD-<6hex>`，按 critical > warning > info 定级，记录服务、摘要、告警指纹；
- 时间线：`incident_created` / `alert_received` 事件；
- 审计链：`incident.created` 等动作追加 SHA-256 hash chain，`GET /api/v1/audit/verify` 全链校验并定位首个异常记录；
- 控制台：事故列表、事故详情（告警明细、时间线、审计链），15 秒自动刷新；
- 健康检查：`/healthz`、`/readyz`（数据库 + 去重存储）；
- 验收脚本：`scripts/smoke_m1.py` 端到端 7 步检查；`scripts/send_test_alert.sh` 模拟告警。

> 尚未实现（按路线图推进）：真实 Alertmanager/Prometheus 接入、ack/resolve 状态机、登录与 RBAC、Runbook DSL、审批、K8s/Nginx 真实执行、回放复盘、K8s 部署。

## 4. 架构

### 4.1 M1 实际运行架构（Docker Compose）

```text
  curl / 浏览器 / Alertmanager
            │
            ▼  :8080
     ┌─────────────┐
     │    Nginx     │  统一入口；后续做灰度、限流、维护页降级
     └──────┬──────┘
            │ :8000 (仅内网 expose，不直接暴露宿主机)
     ┌──────▼──────────────────────────────┐
     │  FastAPI app (DutyFlow)             │
     │  webhook / incidents / audit / UI   │
     └───┬──────────┬───────────┬──────────┘
         │          │           │
     ┌───▼───┐  ┌───▼───┐   ┌───▼─────┐
     │ MySQL │  │ Redis │   │RabbitMQ │
     │ 8.0   │  │ 7     │   │3.13     │
     └───────┘  └───────┘   └─────────┘
     事故/告警/  去重/锁/     事件总线
     时间线/审计  状态        (M2 接入)
```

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
| **MySQL 8.0** | 事故、告警、时间线、审计链、Runbook 运行记录、审批记录等强一致数据 | 已建 4 表并接入 | M2/M3/M4 扩表；M4 审计链改行锁串行 |
| **Redis 7** | 告警去重（SET NX EX）、并发控制、幂等键、状态缓存、限流 | 已用于去重 | M2 状态锁、M3 审批/执行幂等、M4 运行锁 |
| **RabbitMQ** | 事件总线：事故事件、通知、异步消费者；比 Kafka 更省资源，适合 4C8G | 已随 compose 启动，M1 未接业务 | M2 接入事件与通知消费者 |
| **Docker / Compose** | 本地与云端 M1–M3 的一键部署、镜像构建、环境一致性 | 已提供 Dockerfile + compose | M4 镜像构建并导入 K8s；Compose 保留为回退方案 |
| **Kubernetes** | 运行 DutyFlow、演示行情服务、Nginx；ServiceAccount + RBAC 限定执行器只能操作指定资源；rollout undo / scale 等真实止损动作 | 未开始 | M4（云上 k3s 公网演示 + 本地 3 节点 kubeadm 验证） |
| **Prometheus + Alertmanager** | 采集演示服务指标、触发 `HighLatency` 告警并回调 DutyFlow | 未开始 | M2 真实告警接入 |
| **Grafana / Loki** | 看板与日志聚合，辅助演示与排障 | 未开始 | M6 可选（时间不够可砍） |
| **ConfigMap / Nacos** | 配置与 Runbook 参数、交易时段、告警阈值；K8s 内用 ConfigMap，Nacos 为可选扩展 | 暂用 `.env` 与代码内配置 | M4 用 ConfigMap/Secret；Nacos 可选 |
| **Vault / SealedSecrets** | 生产密钥管理；M1 用 `.env`，不进 Git | 未开始 | M6 安全加固可选；至少 Secrets 不入库 |

## 5. 快速开始

### 5.1 云主机 / 任意带 Docker 的 Linux（推荐，M1 正式验收路径）

前置：Linux（Rocky 9 / Ubuntu 22.04+），4C8G 推荐（最低 2C4G 较紧），已装 Docker 与 Compose v2；安全组只放行 22、8080（以及后续需要的 80/443），**不要放行 3306 / 6379 / 5672 / 15672**。

```bash
git clone <你的 dutyflow 仓库地址> dutyflow
cd dutyflow
cp .env.example .env
# 编辑 .env：至少改 WEBHOOK_TOKEN、MYSQL_ROOT_PASSWORD、MYSQL_PASSWORD、RABBITMQ_PASSWORD
# 密码只用字母数字，避免 URL 转义问题
docker compose up -d --build
docker compose ps
curl -sS http://127.0.0.1:8080/healthz
curl -sS http://127.0.0.1:8080/readyz
python3 scripts/smoke_m1.py
```

若主机没有 `python3`，可在 app 容器内执行同一脚本（镜像已包含 `scripts/`）：

```bash
docker compose exec -e BASE_URL=http://127.0.0.1:8000 app python scripts/smoke_m1.py
```

验收通过会看到 7 步输出并以 `M1 SMOKE PASSED` 结束。浏览器打开 `http://<公网IP>:8080` 即可看到事故台。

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
$env:DATABASE_URL='sqlite:///./dev.db'
$env:DEDUPE_BACKEND='memory'
$env:WEBHOOK_TOKEN='dev-webhook-token'
.\.venv\Scripts\python.exe scripts\init_db.py
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8080
# 另开一个终端：
.\.venv\Scripts\python.exe scripts\smoke_m1.py
```

说明：SQLite + `memory` 去重只用于无 Docker 时跑通界面与业务逻辑；**Redis 去重、MySQL 建表、Nginx 入口必须在 Docker Compose 环境验收**。

### 5.3 自动化测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 2026-12-22：6 passed
```

测试环境：SQLite 临时库 + 内存去重 + 测试 token；覆盖建单/去重、401、resolved-only 忽略、不同告警组建两单、审计篡改检测、health/ready。

## 6. API 速览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/webhooks/alertmanager` | Alertmanager webhook；`Authorization: Bearer <WEBHOOK_TOKEN>`；返回 `accepted` / `duplicate` / `ignored`，并发冲突 409 |
| GET | `/api/v1/incidents?limit=50` | 事故列表（按创建时间倒序，limit 1–200） |
| GET | `/api/v1/incidents/{id}` | 事故详情：incident + alerts + events + audit |
| GET | `/api/v1/audit/verify` | 校验整条审计链；返回 `valid`、`entries`、`broken_at`、`reason` |
| GET | `/healthz` | 存活检查 |
| GET | `/readyz` | 就绪检查：`database`、`dedupe`、`dedupe_backend`；异常返回 503 |
| GET | `/`、`/incidents/{id}` | 值班控制台与事故详情页 |
| GET | `/docs` | FastAPI Swagger |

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
- MySQL/Redis/RabbitMQ 端口只绑定 `127.0.0.1`（compose 内），公网只暴露 Nginx 的 8080；
- 审计链用于**篡改可发现**，不是防抵赖的法定存证；后续可加签名/外部时间戳；
- 控制台登录、RBAC、四眼审批在 M3 实现；M1–M2 控制台为演示态，不应直接暴露在不可信公网。

## 10. 目录结构

```text
dutyflow/
├── app/                      # FastAPI 应用
│   ├── api/                  # health / webhooks / incidents / audit 路由
│   ├── services/             # alert_ingest 告警接入与建单
│   ├── audit.py              # 审计 hash chain
│   ├── dedupe.py             # Redis / 内存去重
│   ├── models.py             # SQLAlchemy 模型
│   ├── schemas.py            # Pydantic 模型
│   ├── config.py             # 环境变量配置
│   ├── db.py                 # engine / session
│   ├── timeutil.py           # naive UTC 工具
│   └── main.py               # 控制台与 app 装配
├── templates/                # Jinja2 控制台页面
├── sql/001_init.sql          # MySQL 初始化 DDL
├── deploy/nginx/dutyflow.conf
├── scripts/                  # send_test_alert.sh / smoke_m1.py / init_db.py
├── tests/                    # pytest 测试
├── docs/                     # DAY1 / ROADMAP / 证据目录
├── docker-compose.yml        # M1 一键环境
├── Dockerfile
└── requirements*.txt
```

## 11. 文档

- [docs/DAY1.md](docs/DAY1.md)：Day 1（2026-12-23）云主机采购、启动、验收、排障与回传清单；
- [docs/ROADMAP.md](docs/ROADMAP.md)：完整目标架构、M1–M6 阶段拆分、验收、风险、技能与展示方式；
- [docs/evidence/](docs/evidence/)：截图、验收输出等证据（M1 起逐步积累）。

## 12. 路线图摘要

| 阶段 | 时间 | 目标 | 核心验收 |
| --- | --- | --- | --- |
| M1 | 12/23–12/24 | 告警→事故→Redis 去重→审计链 | `smoke_m1.py` 通过；控制台可见；审计链可验 |
| M2 | 12/25–12/31 | 真实 Alertmanager + 演示服务 + ack/resolve + MQ 通知 | 真实告警自动建单；状态流转；重复告警不重复通知 |
| M3 | 1/1–1/12 | Runbook DSL + dry-run + 登录/RBAC + 四眼审批 + 交易时段冻结 | 无审批不能执行；自审批被拒；冻结时段被拒；全程审计 |
| M4 | 1/13–1/27 | K8s/Nginx 执行器 + RBAC + 回滚 + 审计并发安全 | 一键回滚/维护页；执行后验证；失败回滚；审计链不分叉 |
| M5 | 1/28–2/7 | 事故回放 + 复盘生成 + 证据导出 | 从事件/审计还原时间线；导出复盘包；篡改可发现 |
| 缓冲 | 2/8–2/14 | 春节缓冲/收尾 | 只修不扩 |
| M6 | 2/15–2/20 | 云上最终部署、监控、演示视频、简历与面试 | 公网可演示；5–8 分钟视频；README/简历定稿 |

### 已知限制（M1）

- 单实例假设，审计链未做并发行锁（M4 解决）；
- 控制台无登录鉴权（M3 解决），仅演示用；
- RabbitMQ 已启动但 M1 未接业务（M2 接入）；
- Docker Compose 尚未在本机实际启动（Docker daemon 未运行）；配置已校验，待 Day 1 云主机验收；
- 未接入真实 Prometheus/Alertmanager（M2）；未实现 K8s 执行（M4）；
- 无域名/HTTPS，先用 `http://<公网IP>:8080`。
