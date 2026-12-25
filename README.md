# DutyFlow

> **面向金融值班的可执行 Runbook 与应急审计平台**
> 告警不是终点：从「告警 → 建单 → 定级 → 双人审批 → K8s/Nginx 止损 → 验证 → 证据链 → 回放复盘」，把值班处置变成可审计、可回滚、可演练的工程流程。

当前状态（2026-12-25）：**M1「告警 → 事故 → 去重 → 审计链」、M1.5「单用户登录 + 界面重做」、M2「真实 Prometheus/Alertmanager 告警 + 值班状态机（ack/resolve）+ RabbitMQ 通知」与 M3「Runbook DSL + 多角色 RBAC + 四眼审批 + 交易时段冻结 + dry-run 处置计划」均已在阿里云主机完成验收**。M1.5 记录见 [docs/evidence/M1.5-cloud-acceptance.md](docs/evidence/M1.5-cloud-acceptance.md)，M2 记录见 [docs/evidence/M2-cloud-acceptance.md](docs/evidence/M2-cloud-acceptance.md)，M3 记录见 [docs/evidence/M3-cloud-acceptance.md](docs/evidence/M3-cloud-acceptance.md)；步骤见 [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md)、[docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md) 与 [docs/M3-RUNBOOK-APPROVAL.md](docs/M3-RUNBOOK-APPROVAL.md)；云上 `main` @ `931597f`。M3 本地 `pytest` 51 passed、14 步 `smoke_m3.py` 通过；云上 9 服务、迁移 001–003、多角色审批/冻结/执行请求验收通过并留存 12 张截图（`docs/evidence/ui/cloud-m3/`），`M3-*` 终端证据 7 个文件（smoke/compose/healthz/readyz/validate/users/app 日志）已回传归档下一步 M4（K8s/Nginx 真实执行器）。完整目标架构、M1–M6 里程碑与验收标准见 [docs/ROADMAP.md](docs/ROADMAP.md)。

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

## 3. 当前已实现（M1 + M1.5 + M2 + M3）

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

**Runbook、四眼审批与交易时段冻结（M3）**

- 多角色 RBAC：`值班员 requester / 审批人 approver / 管理员 admin`；数据库账号由 `scripts/seed_users.py` 维护（演示账号 `oncall / approver1 / approver2`），管理员 `opsadmin` 仍来自 `.env`；权限在 API 层硬校验，页面按钮只是提示；
- Runbook DSL：`runbooks/*.yaml`（前置条件、爆炸半径、步骤、验证、回滚）；动作白名单 `k8s.get_rollout`、`k8s.rollout_undo`、`nginx.enable_maintenance`、`nginx.disable_maintenance`、`http.check`，参数限定 `namespace=dutyflow`、`deployment/upstream=market-query-svc` 与固定内部 URL；加载时校验并计算 `sha256`；内置 3 个预案（只读排查 / Nginx 维护页 / 回滚上一版本）；
- 处置计划（dry-run）：事故页「可执行预案」→ 生成计划（保存预案快照 + 摘要，不产生副作用）→ `/runbook-runs/{id}` 展示爆炸半径、步骤、验证、回滚、原始快照；预案文件变化后拒绝执行（`runbook_changed`）；
- 四眼审批：提交审批后需 2 名不同审批人通过（`APPROVAL_QUORUM`，默认 2）；发起人/生成人不能审批自己的计划；同一审批人只能投一票（`(run_id, approver)` 唯一）；审批与执行窗口默认 30 分钟（`APPROVAL_TTL_SECONDS`），超时惰性标记 `expired`；
- 交易时段冻结：CST 周一至周五 `09:15–11:30`、`13:00–15:00` 对破坏性预案默认冻结——冻结窗口内**提交审批必须填写 break-glass 原因**（否则 `break_glass_reason_required`）；已通过但未带 break-glass 的计划，解冻前**请求执行会被 `freeze_blocked` 拦下**；管理员可按日期覆盖为「全天冻结 / 不冻结」并写审计；break-glass 仍须 2 名审批人且全程留痕；
- 审批队列 `/approvals`：待审批 / 已通过待执行 / 已请求执行 / 驳回或过期、历史计划、变更冻结窗口与覆盖管理；导航显示待审批数量徽标；
- 计划状态 `planned → pending_approval → approved | rejected | expired`，通过后可 `execution_requested`（本阶段只请求执行，真实 K8s/Nginx 操作与验证回写在 M4）；
- 审计链新增 `runbook.planned`、`approval.requested`、`approval.approved`、`approval.rejected`、`runbook.execution_requested`、`runbook.expired`、`config.change_window_override`、`config.change_window_clear`；时间线新增 `runbook_*` 事件；本阶段不发 MQ 通知；

**审计与安全（M1 / M1.5 / M3）**

- 审计链：`incident.created`、`incident.acknowledged`、`incident.resolved`、`alert.resolved`、`auth.login`、`auth.logout`、`runbook.*`、`approval.*`、`config.change_window_*` 等动作追加 SHA-256 hash chain，`GET /api/v1/audit/verify` 全链校验并定位首个异常记录；
- 登录与会话（M1.5 / M3）：PBKDF2-HMAC-SHA256（600k 迭代）密码哈希；Redis 服务端会话 + `HttpOnly; SameSite=Lax` Cookie；未登录页面 303 到 `/login`、API 返回 401；登录/登出写入审计链；会话解析时再核对 `users` 表的角色与 `is_active`，停用账号/改密后旧会话失效；
- 控制台：事故值班台（统计、筛选、冻结状态、待审批横幅、审计链侧栏、服务分布、值班备忘、空状态）、事故详情（处置面板、可执行预案、本事故计划、告警明细、处置时间线、审计链存证、档案字段）、处置预案库、处置计划详情、审批队列、登录页、404 页；15 秒快照轮询，发现变化才刷新；移动端卡片式布局；统一「Ops Ledger」设计语言；

**验收与工具**

- 健康检查：`/healthz`、`/readyz`（数据库 + 去重存储）；
- `scripts/smoke_m1.py`：登录 + 建单/去重/审计链 10 步；`scripts/smoke_m2.py`：默认 12 步（真实延迟注入 → 告警 → 建单 → API/表单处置 → 告警恢复 → 通知落库 → 审计）；`scripts/smoke_m3.py`：14 步（角色登录、冻结窗口、生成 dry-run 计划、四眼审批、break-glass、角色边界、审计链、清除覆盖、登出重放拦截）；
- `scripts/seed_users.py`：创建/重置演示角色账号（`--demo` 默认复用 `deploy/demo_users.txt` 中已有密码，保持固定；文件不存在才随机生成；`--rotate` 才轮换；600 权限、已 gitignore）；`scripts/validate_runbooks.py`：校验预案并输出 `sha256`；`scripts/m3_prepare.sh`：云端迁移 + 复用/生成演示账号 + 拷回凭据文件（默认不轮换）；
- `scripts/set_admin_password.py`：生成/重置管理员密码；`scripts/m2_prepare.sh`：从 `.env` 派生 Alertmanager token 文件；`scripts/migrate.py`：迁移记账（001/002/003）；`scripts/m2_trigger_latency.py`：注入延迟并压测 `/quote`；`scripts/send_test_alert.sh`：手工模拟告警；
- 自动化测试：`pytest` 51 passed（M1/M1.5 15 + M2 24 + M3 9 + 演示凭据固定性 3）。

> 尚未实现（按路线图推进）：K8s/Nginx 真实执行器与执行结果回写（M4）、事故回放与复盘导出（M5）、K8s 部署、真实 IM 通知、Grafana/Loki（M6 可选）。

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

登录链路（M1.5 / M3）：`POST /login` 先查 `users` 表（或 `.env` 内置管理员）校验 PBKDF2 密码哈希 → 生成随机会话 ID → Redis `dutyflow:session:<sid>` 存 `[username, password_fp]`（TTL 12h）→ 写 `HttpOnly; SameSite=Lax` Cookie；后续请求由中间件查 Redis，再按 `users` 表核对角色与 `is_active`（停用/改密后旧会话失效），把 `Principal` 放入 `request.state`。

M3 没有新增服务：`runbooks/*.yaml` 由应用启动时加载；`users`、`runbook_runs`、`runbook_approvals`、`freeze_overrides` 落在 MySQL；页面路由新增 `/runbooks`、`/runbook-runs/{id}`、`/approvals`，表单向 `app/main.py` 的处置路由提交并 303 回显 `?notice=`。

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
| **Nginx** | 统一入口、反向代理、后续灰度/限流/维护页降级；Alertmanager webhook 也经它转发；执行器可通过改配置实现「维护页止损」 | 已作为唯一入口（8080→app:8000）；M3 已把维护页建模为 `nginx.enable_maintenance` 预案（dry-run，真实切换在 M4） | M4 增加维护页/限流动作，部署进 K8s |
| **MySQL 8.0** | 事故、告警、时间线、审计链（含登录/登出记录）、通知、用户/角色、Runbook 计划与快照、审批记录、冻结覆盖等强一致数据 | 已建 9 表（incidents/alerts/incident_events/audit_logs/notifications/users/runbook_runs/runbook_approvals/freeze_overrides）+ `schema_migrations` | M4 增加执行步骤/结果、`audit_chain_state` 行锁 |
| **Redis 7** | 多角色会话（`dutyflow:session:<sid>`）、告警去重（SET NX EX）、并发控制、幂等键、状态缓存、限流 | 已用于去重 + 会话（M3 会话按 `users` 表校验角色/停用） | M4 执行幂等锁/运行锁、M6 可选限流 |
| **RabbitMQ** | 事件总线：事故事件、通知、异步消费者；比 Kafka 更省资源，适合 4C8G | **M2 已接主链路**（`dutyflow.events` + notifier）；**M3 的计划/审批/执行请求暂不发 MQ**（只进时间线与审计） | M4 可接执行事件、M5 回放/复盘复用事件流 |
| **Docker / Compose** | 本地与云端 M1–M3 的一键部署、镜像构建、环境一致性 | 已提供 Dockerfile + 9 服务 compose（M1–M3 验收均用 Compose） | M4 镜像构建并导入 K8s；Compose 保留为回退方案 |
| **Kubernetes** | 运行 DutyFlow、演示行情服务、Nginx；ServiceAccount + RBAC 限定执行器只能操作指定资源；rollout undo / scale 等真实止损动作 | 未开始；M3 的 `execution_requested` 计划已落库等待消费 | M4（云上 k3s 公网演示 + 本地 3 节点 kubeadm 验证） |
| **Prometheus + Alertmanager** | 采集演示服务指标、触发 `HighLatency` 告警并回调 DutyFlow；告警恢复通知 | **M2 已接入**（prometheus:v2.55.1 / alertmanager:v0.27.0） | M6 可选加 Grafana |
| **market-query-svc** | 合成行情演示服务：`/quote`、`/admin/latency`、`/metrics`、`/healthz`；延迟注入触发告警 | **M2 已接入**（仅 127.0.0.1:9102） | 保持为被测服务；M4 可部署进 K8s |
| **notifier** | 独立消费者：消费 `notifications` 队列，幂等落库并打印模拟值班群消息 | **M2 已接入**（compose 服务 `notifier`）；M3 的计划/审批事件暂未发 MQ | M4 可扩执行事件；M6 可接真实 IM webhook |
| **Grafana / Loki** | 看板与日志聚合，辅助演示与排障 | 未开始 | M6 可选（时间不够可砍） |
| **ConfigMap / Nacos** | 配置与 Runbook 参数、交易时段、告警阈值；K8s 内用 ConfigMap，Nacos 为可选扩展 | 暂用 `.env`、`runbooks/*.yaml` 与库内冻结覆盖 | M4 用 ConfigMap/Secret；Nacos 可选 |
| **Vault / SealedSecrets** | 生产密钥管理；当前用 `.env`（不进 Git）与 600 权限 token 文件 | 未开始 | M6 安全加固可选；至少 Secrets 不入库 |

> M1.5 的登录没有引入额外组件：`app/auth.py`（PBKDF2 哈希与 `next` 校验）、`app/sessions.py`（Redis/内存会话存储）与 `app/main.py` 中间件完成；Redis 不可用时按未登录处理（fail closed）。M2 的 MQ 通知没有接真实 IM，只落库 + 日志。M3 同样没有新增服务：`app/runbooks.py`（DSL 加载与校验）、`app/services/users.py`（角色/鉴权）、`app/services/change_window.py`（冻结窗口）、`app/services/runbook_workflow.py`（计划/审批/执行请求状态机）与 4 张新表完成；审批/冻结数据全部落 MySQL，Redis 只承担会话与去重。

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
# 生成管理员登录凭据（写 ADMIN_USERNAME / ADMIN_PASSWORD_HASH，提示输入密码；不写明文）
python3 scripts/set_admin_password.py --username opsadmin --write-env
bash scripts/m2_prepare.sh                 # 从 .env 的 WEBHOOK_TOKEN 生成 Alertmanager token 文件（600）
docker compose up -d --build               # 9 个服务；首次拉取 prometheus/alertmanager 可能较慢
docker compose restart nginx               # app 重建后重新解析 upstream，避免 502
bash scripts/m3_prepare.sh                 # 迁移 001/002/003 + 复用/生成演示账号（默认不轮换）+ 拷回 deploy/demo_users.txt
docker compose ps
curl -sS http://127.0.0.1:8080/healthz
curl -sS http://127.0.0.1:8080/readyz
DUTYFLOW_ADMIN_PASSWORD='<你刚设置的登录密码>' python3 scripts/smoke_m1.py
python3 scripts/smoke_m2.py               # 交互输入登录密码；约 2–4 分钟；输出 M2 SMOKE PASSED
python3 scripts/smoke_m3.py               # 交互输入管理员密码；约 1–2 分钟；输出 M3 SMOKE PASSED
```

若主机没有 `python3`，可在 app 容器内执行同一脚本（镜像已包含 `scripts/`）：`docker compose exec -e BASE_URL=http://127.0.0.1:8000 app python scripts/smoke_m1.py`（`smoke_m2.py` 需要访问宿主机 9102 触发延迟，`smoke_m3.py` 需要读取宿主机 `deploy/demo_users.txt`，建议在宿主机运行）。演示账号 `oncall / approver1 / approver2` 的密码在 `deploy/demo_users.txt`（600 权限、已 gitignore，勿提交/外发）；首次生成后默认**固定不变**，重跑 `m3_prepare.sh` / `seed_users.py --demo` 会复用已有密码，只有显式 `--rotate` 才轮换（想自定义固定密码：把该文件改成 `用户名=密码` 三行后再跑一次 `seed_users.py --demo`）。

**从 M2 升级（已有 `/opt/dutyflow` 与 `.env`）**：

```bash
cd /opt/dutyflow
# 上次验收在云上生成、尚未入库的 M2 证据文件先挪走，避免 merge 被未跟踪文件挡住
mkdir -p /opt/dutyflow-backup && mv docs/evidence/M2-* /opt/dutyflow-backup/ 2>/dev/null || true
git fetch https://github.com/2088194197-boop/dutyflow.git main
git merge --ff-only FETCH_HEAD
docker compose up -d --build      # 重建 app/notifier 镜像（带 sql/003、runbooks/、seed_users.py）
docker compose restart nginx      # app 重建后必须重启 nginx
docker compose exec app python scripts/migrate.py   # 或直接 bash scripts/m3_prepare.sh（含迁移）
bash scripts/m3_prepare.sh        # 迁移 003 + 复用/生成演示账号（默认不轮换）+ 拷回 deploy/demo_users.txt
python3 scripts/smoke_m3.py
```

> **演示账号密码**：默认复用 `/opt/dutyflow/deploy/demo_users.txt` 中已有值，重跑 `m3_prepare.sh` 不会轮换；想改成自己的固定密码，先把该文件写成 `oncall=...`、`approver1=...`、`approver2=...` 三行（每行 ≥12 位），再 `bash scripts/m3_prepare.sh` 即写入数据库并保持固定。
>
> **顺序很重要**：`m3_prepare.sh` 在 app 容器内执行 `migrate.py` 与 `seed_users.py`，旧镜像里没有 003 与 seed 脚本，必须先 `up -d --build`。若改了 `WEBHOOK_TOKEN`，或 alertmanager 启动早于 token 文件生成：`docker compose up -d --force-recreate app alertmanager && docker compose restart nginx`。完整步骤、排障、证据归档与回滚见 [docs/M3-RUNBOOK-APPROVAL.md](docs/M3-RUNBOOK-APPROVAL.md) 第 10–11 节与 [docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md) 第 9 节。

**从 M1.5 及更早版本升级**：先按 [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md) 第 6 节设置管理员凭据，再按 [docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md) 第 9 节升到 M2，最后按上面的 M2 → M3 步骤执行。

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
# 默认复用 deploy\demo_users.txt 中已有密码（第一次随机生成；想自定义固定密码：先把该文件写成 用户名=密码 三行再运行；--rotate 才轮换）
.\.venv\Scripts\python.exe scripts\seed_users.py --demo --out deploy\demo_users.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 另开一个终端：
$env:BASE_URL='http://127.0.0.1:8000'
$env:DUTYFLOW_ADMIN_PASSWORD='<你刚设置的登录密码>'
.\.venv\Scripts\python.exe scripts\smoke_m1.py
.\.venv\Scripts\python.exe scripts\smoke_m2.py --skip-alert --skip-queue-check
.\.venv\Scripts\python.exe scripts\smoke_m3.py --demo-users deploy\demo_users.txt
```

说明：SQLite + `memory` 去重/会话/事件总线只用于无 Docker 时跑通界面与状态机；**Redis 去重与会话、MySQL 建表与迁移、Nginx 入口、Prometheus/Alertmanager 真实告警链路、RabbitMQ 通知必须在 Docker Compose 环境验收**（`smoke_m2.py` 默认模式会调用真实 `m2_trigger_latency.py` 并等待真实告警）。`smoke_m3.py` 是纯状态机/HTTP 流程（不依赖真实告警），本地 SQLite 也能完整跑通 14 步；演示账号密码固定保存在 `deploy/demo_users.txt`（`seed_users.py --demo` / `m3_prepare.sh` 默认复用，不会每次轮换；`--rotate` 才轮换）。`scripts/set_admin_password.py` 交互输入密码（不回显）；也可用 `--generate` 生成一个强密码。

### 5.3 自动化测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 2026-12-25：51 passed, 1 warning（StarletteDeprecationWarning: httpx → httpx2，可忽略）
```

测试环境：SQLite 临时库 + 内存去重/会话/事件总线 + 测试 token；覆盖建单/去重、webhook 401、resolved-only 忽略、不同告警组建两单、审计篡改检测、health/ready、登录/登出、匿名拦截与 401、`next` 站内校验、旧 Cookie 重放、登录登出审计、404 页、安全头与 CSP、静态资源缓存，M2 的状态机（ack/resolve/409/隐式确认/备注/actor 不可伪造/审计/事件）、告警恢复（更新告警、事件、审计、不自动关单、幂等）、通知消费幂等与坏消息处理、事件发布失败不影响业务、迁移脚本、演示服务接口与延迟注入，以及 M3 的 Runbook DSL 校验（非法动作/越界参数/必填验证与回滚/步骤 id 唯一）、冻结窗口（交易时段边界/周末/覆盖优先级）、计划生成与前置条件、四眼审批（自审禁止/重复投票/驳回/过期/break-glass）、角色 API 边界（403/409）、计划详情页与审批队列页面、审计与时间线事件，以及演示凭据固定性（`--demo` 复用不轮换 / 自定义文件 / `--rotate` / 短密码拒绝）。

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
| GET | `/api/v1/runbooks`、`/api/v1/runbooks/{name}` | 预案库 / 单个预案（含 `sha256`、步骤、爆炸半径、前置条件）；**需登录** |
| POST | `/api/v1/incidents/{id}/runbooks/{name}/plan` | 生成 dry-run 处置计划（201；值班员/管理员；前置条件不满足 409）；**需登录** |
| GET | `/api/v1/runbook-runs?limit=50`、`/api/v1/runbook-runs/{id}` | 处置计划列表 / 详情（含当前用户 `can`、审批记录、时间线、审计、快照）；**需登录** |
| POST | `/api/v1/runbook-runs/{id}/request-approval`、`/approve`、`/reject`、`/execute` | 计划状态流转：提交四眼审批 / 审批通过 / 驳回 / 请求执行；自审 403、重复投票 409、冻结 409、过期 409；可选 JSON body `{"note": "..."}`；**需登录** |
| GET | `/api/v1/config/change-window` | 当前冻结状态、下一次切换、未来 14 天人工覆盖；**需登录** |
| PUT / DELETE | `/api/v1/config/change-window/override` | 管理员设置/清除某日冻结覆盖（`effective_date` 缺省=今天 CST、`mode=force_frozen/force_open`、`note`）；非管理员 403；**需登录** |
| POST | `/login` | 控制台登录（表单 `username`、`password`、`next`）；账号来自 `users` 表或 `.env` 管理员；成功 303 + `Set-Cookie: dutyflow_session`，失败 401；公开 |
| GET | `/logout` | 注销：删除 Redis 会话 + 写 `auth.logout` 审计 + 清 Cookie；303 回 `/login` |
| GET | `/healthz` | 存活检查；公开 |
| GET | `/readyz` | 就绪检查：`database`、`dedupe`、`dedupe_backend`；异常返回 503；公开 |
| POST | `/incidents/{id}/acknowledge`、`/incidents/{id}/resolve` | 控制台表单入口（`note` 表单字段；需值班员/管理员）；成功 303 回详情并带 `?notice=acked` 或 `resolved`，冲突带 `?notice=already_acknowledged` 或 `already_resolved`；未登录 303 到登录页 |
| GET | `/`、`/incidents/{id}` | 值班控制台与事故详情页（含可执行预案、本事故计划）；未登录 303 到 `/login?next=...` |
| GET | `/runbooks`、`/runbook-runs/{id}`、`/approvals` | 处置预案库、处置计划详情、审批队列（含变更冻结窗口与管理员覆盖）；未登录 303 到登录页 |
| POST | `/incidents/{id}/runbooks/{name}/plan`、`/runbook-runs/{id}/request-approval`、`/approve`、`/reject`、`/execute` | 控制台表单入口，成功 303 回计划页并带 `?notice=...`；错误码回显（如 `freeze_blocked`、`self_approval_forbidden`、`duplicate_approval`） |
| POST | `/runbooks/change-window/override`、`/runbooks/change-window/clear` | 管理员表单：设置/清除当日冻结覆盖；非管理员 303 回审批队列带 `?notice=forbidden_role` |
| GET | `/docs`、`/redoc`、`/openapi.json` | FastAPI 文档（公开；业务 API 本身仍受登录保护） |

内部端口（仅 `127.0.0.1`）：`market-query-svc` `:9102`（`/quote`、`/admin/latency`、`/metrics`、`/healthz`）、Prometheus `:9090`、Alertmanager `:9093`。

## 7. 数据模型（M1–M3）

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `incidents` | `incident_no`、`title`、`severity`、`status`、`service`、`source_key`、`acknowledged_at`、`resolved_at`、时间戳 | 一次事故；`incident_no` 与 `source_key` 唯一；`status` 为 `open/acknowledged/resolved` |
| `alerts` | `incident_id`、`fingerprint`、`alertname`、`severity`、`status`、`labels_json`、`annotations_json`、`starts_at`、`ends_at` | 事故下的告警明细；`(incident_id, fingerprint)` 唯一；告警恢复时 `status=resolved`、写 `ends_at` |
| `incident_events` | `incident_id`、`event_type`、`actor`、`message`、`payload_json` | 时间线事件：`incident_created`、`alert_received`、`incident_acknowledged`、`incident_resolved`、`alert_resolved`，M3 增加 `runbook_planned`、`runbook_approval_requested`、`runbook_approval_recorded`、`runbook_approved`、`runbook_rejected`、`runbook_execution_requested`、`runbook_expired` |
| `audit_logs` | `incident_id`、`action`、`actor`、`payload_json`、`prev_hash`、`entry_hash`、`created_at` | 全局 hash chain；`entry_hash` 唯一；`incident_id` 可为 NULL（登录/登出/冻结覆盖） |
| `notifications` | `event_key`（唯一）、`event_type`、`incident_id`、`incident_no`、`channel`、`message`、`payload_json`、`created_at` | M2 通知消费者落库；`event_key=event_id` 幂等；`incident_id` FK `ON DELETE SET NULL` |
| `users` | `username`（唯一）、`role`、`display_name`、`password_hash`、`is_active`、时间戳 | M3 业务账号：`requester / approver / admin`；`opsadmin` 环境管理员不写此表；登录/会话解析按 `users` 校验角色与启用状态 |
| `runbook_runs` | `run_no`（唯一）、`incident_id`、`runbook_name/title/version`、`risk`、`destructive`、`break_glass`、`break_glass_reason`、`status`、`snapshot_json`、`snapshot_sha256`、`plan_json`、`created_by/requested_by/approved_at/...`、`approval_expires_at`、`execution_expires_at`、`rejected_by/at/reason`、`execution_requested_by/at/note`、`expired_at` | M3 处置计划：dry-run 快照 + 审批/执行状态；`incident_id` FK CASCADE |
| `runbook_approvals` | `run_id`、`approver`、`decision`、`note`、`created_at` | M3 审批投票；`UNIQUE(run_id, approver)` 保证一人一票；FK CASCADE |
| `freeze_overrides` | `effective_date`（PK，CST 日期）、`mode`、`note`、`updated_by`、`updated_at` | M3 人工冻结覆盖：`force_frozen` / `force_open`；优先于自动交易时段规则 |
| `schema_migrations` | `version`、`applied_at` | M2 起由 `scripts/migrate.py` 维护的迁移记账表（M3 增加 003） |

DDL 见 [sql/001_init.sql](sql/001_init.sql)、[sql/002_m2_notifications.sql](sql/002_m2_notifications.sql) 与 [sql/003_m3_runbooks.sql](sql/003_m3_runbooks.sql)；ORM 模型见 [app/models.py](app/models.py)；迁移说明见 [docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md) 第 6 节与 [docs/M3-RUNBOOK-APPROVAL.md](docs/M3-RUNBOOK-APPROVAL.md) 第 6 节。

## 8. 审计链

- 创世哈希：`0` × 64；
- 每条记录：`entry_hash = SHA256(prev_hash | action | actor | incident_id | canonical_json(payload) | created_at)`；
- `canonical_json` 使用 `sort_keys=True`、无多余空格、保留中文；
- `GET /api/v1/audit/verify` 从头复算，返回首个不一致记录的 `broken_at`；
- 动作：`incident.created`、`incident.acknowledged`、`incident.resolved`、`alert.resolved`、`auth.login`、`auth.logout`、`runbook.planned`、`approval.requested`、`approval.approved`、`approval.rejected`、`runbook.execution_requested`、`runbook.expired`、`config.change_window_override`、`config.change_window_clear`；
- 计划/审批的动作记录 `incident_id` 关联到事故；审批快照（`snapshot_json` + `snapshot_sha256`）落在 `runbook_runs`，用于发现「审批后预案被改」；
- 状态流转的「更新事故/告警/计划 + 时间线 + 审计」在同一 DB 事务；MQ 事件在 commit 之后发布（M3 的计划/审批不发布 MQ）；
- 当前为单实例假设，追加时取最后一条并 flush；M4 引入执行器与并发审批前，改为数据库行锁/串行队列，避免链分叉。

## 9. 安全与合规

- 本仓库只使用**合成/演示数据**，不接入真实交易、不接入实习单位网络，不使用实习单位任何数据或截图；`market-query-svc` 行情为随机合成；
- `.env` 已被 `.gitignore` 忽略；公网部署前必须修改默认密码与 `WEBHOOK_TOKEN`；Alertmanager token 文件 `deploy/alertmanager/webhook_token` 由脚本派生、600 权限、已 gitignore；
- 多角色登录（M1.5 / M3）：PBKDF2-HMAC-SHA256（600,000 迭代）密码哈希、Redis 服务端会话、`HttpOnly; SameSite=Lax` Cookie、登录/登出写审计链；会话解析时按 `users` 表核对角色与 `is_active`；明文密码不入库、不进 Git；
- 演示/业务账号：明文只写入 `deploy/demo_users.txt`（600 权限、已 gitignore；`--demo` / `m3_prepare.sh` 默认复用固定密码、不轮换，`--rotate` 才轮换；公网演示的固定密码请自行换成不易猜的值，不要复用云主机/仓库/管理员密码）；管理员 `opsadmin` 的密码哈希只放 `.env`；生产/公开演示前应改掉演示账号或删除该文件；
- 操作者身份只取自登录会话；`X-Actor` 请求头被忽略（`smoke_m2.py` 含伪造头测试）；
- 当前公网为 `http://<IP>:8080`，`COOKIE_SECURE=false`；上 HTTPS 后改为 `true`；登录失败尚无速率限制/锁定，长期公网开放前建议在 Nginx 加 `limit_req` 或接入 WAF；
- MySQL/Redis/RabbitMQ/Prometheus/Alertmanager/market-query-svc 端口只绑定 `127.0.0.1`（compose 内），公网只暴露 Nginx 的 8080；Prometheus/Alertmanager 无鉴权，故严禁直接暴露公网；
- 审计链用于**篡改可发现**，不是防抵赖的法定存证；后续可加签名/外部时间戳；
- 多角色 RBAC 与四眼审批已在 M3 实现（API 硬校验、自审禁止、一人一票、审批/执行窗口 30 分钟、交易时段冻结与 break-glass 留痕）；**CSRF token、登录限速/锁定、账号停用 UI 仍未实现**，公开演示时仍建议限制来源或加 Nginx 限流；
- 审计链仅用于篡改可发现，不防内部人删库；演示环境不要使用真实敏感数据。

## 10. 目录结构

```text
dutyflow/
├── app/                      # FastAPI 应用
│   ├── api/                  # health / webhooks / incidents / audit / notifications / runbooks / config 路由
│   ├── services/             # alert_ingest、incident_actions、users（角色/鉴权）、change_window（冻结窗口）、runbook_workflow（计划/审批/执行请求）
│   ├── workers/notifier.py   # RabbitMQ 通知消费者（幂等落库 + 模拟值班群）
│   ├── static/               # app.css / app.js / favicon.svg（无外链资源）
│   ├── runbooks.py           # Runbook DSL 模型、加载、校验与动作白名单
│   ├── auth.py               # PBKDF2 密码哈希、密码策略、next 站内校验
│   ├── sessions.py           # Redis / 内存服务端会话
│   ├── messaging.py          # 事件发布与 RabbitMQ 拓扑（Memory/RabbitMQ）
│   ├── webmeta.py            # 操作者/IP/UA 提取、require_role（不信任 X-Actor）
│   ├── audit.py              # 审计 hash chain
│   ├── dedupe.py             # Redis / 内存去重
│   ├── models.py / schemas.py / config.py / db.py / timeutil.py
│   └── main.py               # 登录/登出、多角色鉴权中间件、控制台/计划/审批页面与表单路由
├── templates/                # Jinja2 页面（login / console_base / index / incident / runbooks / runbook_run / approvals / error）
├── runbooks/                 # M3 预案：inspect-market-query / open-maintenance-page / rollback-market-query
├── demo/market-query-svc/    # 合成行情演示服务（/quote /admin/latency /metrics）
├── deploy/
│   ├── nginx/dutyflow.conf
│   ├── prometheus/{prometheus.yml,alerts.yml}
│   └── alertmanager/{alertmanager.yml,README.md}
├── sql/                      # 001_init.sql / 002_m2_notifications.sql / 003_m3_runbooks.sql
├── scripts/                  # smoke_m1.py / smoke_m2.py / smoke_m3.py / migrate.py / m2_prepare.sh / m3_prepare.sh / m2_trigger_latency.py / set_admin_password.py / seed_users.py / validate_runbooks.py / send_test_alert.sh / init_db.py
├── tests/                    # pytest 测试（51 例）
├── docs/                     # DAY1 / ROADMAP / M1.5-AUTH-UI / M2-ALERT-ACTION / M3-RUNBOOK-APPROVAL / 证据目录
├── docker-compose.yml        # 9 服务一键环境
├── Dockerfile
└── requirements*.txt
```

## 11. 文档

- [docs/DAY1.md](docs/DAY1.md)：Day 1（2026-12-23）云主机采购、启动、验收、排障与回传清单；
- [docs/QA-M1.md](docs/QA-M1.md)：M1/M1.5 复盘问答——昨天真实踩过的坑与处理（采购、安全组、镜像源、GitHub、Nginx 502、登录/界面返工、本地验证）；
- [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md)：单用户登录、鉴权设计、界面重做、本地验收记录、云主机更新与回滚步骤；
- [docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md)：真实告警链路、演示服务与规则、状态机、事件总线与通知幂等、迁移、配置、本地验证、云主机部署验收、排障与回滚；
- [docs/M3-RUNBOOK-APPROVAL.md](docs/M3-RUNBOOK-APPROVAL.md)：多角色 RBAC、Runbook DSL 与动作白名单、处置计划状态机、四眼审批、交易时段冻结与 break-glass、数据模型、页面、本地验证、云主机部署验收、排障与已知限制；
- [docs/TECH-STACK.md](docs/TECH-STACK.md)：技术栈全景——框架/库/平台/自研四层、9 个容器逐层讲清、登录/告警/Runbook 三条链路串讲、面试问法与学习顺序；
- [docs/ROADMAP.md](docs/ROADMAP.md)：完整目标架构、M1–M6 阶段拆分、验收、风险、技能与展示方式；
- [docs/evidence/](docs/evidence/)：截图、验收输出等证据（M1 起逐步积累）。

## 12. 路线图摘要

| 阶段 | 时间 | 目标 | 核心验收 |
| --- | --- | --- | --- |
| M1 | 12/23–12/24 | 告警→事故→Redis 去重→审计链（已完成云端验收） | `smoke_m1.py` 通过；控制台可见；审计链可验 |
| M1.5 | 12/23 | 单用户登录 + Redis 会话 + 登录/登出审计 + 值班台界面重做（已完成云端验收） | 未登录被拦；登录后可用；旧 Cookie 重放失效；`smoke_m1.py` 10 步通过；15 个测试通过 |
| M2 | 12/23–12/24 | 真实 Alertmanager + 演示服务 + ack/resolve + MQ 通知（已完成云端验收） | 真实告警自动建单；状态流转；告警恢复不自动关单；重复通知只落一条；`smoke_m2.py` 12/12 通过；39 个测试通过 |
| M3 | 12/24–12/25 | Runbook DSL + dry-run + 多角色 RBAC + 四眼审批 + 交易时段冻结（已完成云端验收） | 无审批不能执行；自审批被拒；冻结时段被拒；全程审计；`smoke_m3.py` 14/14；51 个测试通过；云上 12 张截图与审计链 entries=115 |
| M4 | 12/25–1/10 | K8s/Nginx 真实执行器 + RBAC + 回滚 + 审计并发安全 | 一键回滚/维护页；执行后验证；失败回滚；审计链不分叉 |
| M5 | 1/11–1/25 | 事故回放 + 复盘生成 + 证据导出 | 从事件/审计还原时间线；导出复盘包；篡改可发现 |
| 缓冲 | 2/8–2/14 | 春节缓冲/收尾 | 只修不扩 |
| M6 | 2/15–2/20 | 云上最终部署、监控、演示视频、简历与面试 | 公网可演示；5–8 分钟视频；README/简历定稿 |

### 已知限制（M1 / M1.5 / M2 / M3）

- 单实例假设，审计链未做并发行锁（M4 解决）；
- 多角色 RBAC、四眼审批与交易时段冻结已实现；但**无 CSRF token、无登录失败限速/锁定、无账号停用 UI**；`/docs` 公开；
- M3 只做计划/审批/执行请求（dry-run），**不真正操作 K8s/Nginx**，执行结果与验证回写在 M4；计划/审批事件暂不发 MQ；
- M3 冻结日历固定（周一至周五 09:15–11:30、13:00–15:00，CST），无法定节假日/临时休市；审批/执行过期为惰性判定；break-glass 为单人事先声明 + 双人审批，无事后复核流；Runbook YAML 启动时加载缓存，改文件需重启 app；账号由 CLI 维护；
- Prometheus/Alertmanager 单实例、无 HA；仅 `HighLatency` 一条真实规则；TSDB 保留 3 天；二者无鉴权、仅绑定 `127.0.0.1`；
- 通知为「模拟值班群」：只落库 + 容器日志，不接真实钉钉/飞书/企业微信；无升级/值班表；
- 事件发布为 commit 后 best-effort，无 outbox（极端情况会丢通知，业务与审计不受影响）；消费者单实例，无死信队列；
- 告警恢复不自动关单（有意设计），事故 resolved 后不可重开；无「误报/忽略」分支；
- 未实现 K8s 执行（M4）；未做 Grafana/Loki 看板与日志聚合（M6 可选）；
- 无域名/HTTPS，先用 `http://<公网IP>:8080`（`COOKIE_SECURE=false`，上 HTTPS 后改 `true`）；
- Docker Compose 已在云主机实际运行并通过 M1、M1.5、M2、M3 验收（M1.5 于 2026-12-23 更新到 `be53fa0`，见 [docs/evidence/M1.5-cloud-acceptance.md](docs/evidence/M1.5-cloud-acceptance.md)；M2 于 2026-12-24 更新到 `442ba72`，见 [docs/evidence/M2-cloud-acceptance.md](docs/evidence/M2-cloud-acceptance.md)；M3 于 2026-12-25 更新到 `931597f`：9 服务、迁移 001–003、多角色审批/冻结/执行请求经用户人工验收与助手 12 步自动化重放通过，12 张云截图见 `docs/evidence/ui/cloud-m3/`，记录见 [docs/evidence/M3-cloud-acceptance.md](docs/evidence/M3-cloud-acceptance.md)，**`M3-*` 终端证据待回传**）；下一步 M4 将 app/nginx/执行器迁入 K8s（云上 k3s 主路线 + 本地 3 节点 kubeadm 验证）。
