# DutyFlow 路线图与项目设计（2026-12-23 → 2027-02-20）

> 本文是内部执行蓝图，不是空泛方向书：每个阶段都写到组件、文件、可运行验收与砍需求顺序。
> 基准日：2026-12-22；目标：2027-02-20 前完成可公网演示的作品包，支撑 2027 年 3 月换实习/工作。

## 0. 采用的假设（若与实际不符，先调整假设再改计划）

| 项 | 假设 | 对计划的影响 |
| --- | --- | --- |
| 人员 | 1 人（你）主做 + AI 辅助；没有稳定队友 | 不排需要多人并行的大型模块；每周留 0.5 天缓冲 |
| 时间 | 每天 2–3 小时（上午约 1h、下午约 1h），每周约 14–21h；春节（2027-02-06 前后）留缓冲 | 按每周 1 个可验收增量排期，不按「一个月一个大功能」 |
| 目标岗位 | 运维开发 > 自动化/云；SRE 暂不作为主投；2027-03 投递，2027-07 毕业 | 简历主线是「Python + 运维自动化 + K8s/Nginx/Redis/MySQL 实战」，不是纯开发或纯算法 |
| 现有基础 | 只系统学过 Python；Git/Docker/SSH 基础可用；FastAPI 没做过；本地 3 台 Rocky 4C4G kubeadm 一主二从；阿里云已实名、GitHub 有 | M2 起边做边补 FastAPI；K8s 从 M4 才真正深入；M1–M3 不碰 K8s 执行器 |
| 云预算 | 100–200 元/月；不买域名、不买 ACK/RDS/云 Redis/Kafka；先月付 1 个月 | 选 1 台 4C8G 轻量/ECS 自建全部中间件；公网用 `http://<IP>:8080`；MQ 用 RabbitMQ 而非 Kafka |
| 合规 | 不接真实交易、不使用实习单位任何数据/截图/内网；所有行情/订单/告警为合成演示数据 | 面试可讲「金融场景抽象」，但不触碰前雇主保密信息 |

> 如果每天投入低于 2h、或 2027-03 前必须同时准备面试/考试，请先砍 M5 的界面回放与 M6 的 Grafana/Loki，保留 M1–M4 主线。

## 1. 一句话定位与要解决的运维实际问题

**DutyFlow：面向金融值班的「可执行 Runbook + 应急审计」平台。**

它解决的不是「告警太少」或「工单没人填」，而是金融值班里三个真实断点：

1. **告警到事故之间没有可靠的去重与建单闭环**：同一组告警反复推送，值班人靠记忆判断是否已处理，容易重复处置或漏处置。
2. **止损动作不可控**：行情查询慢了就有人直接 `kubectl rollout undo` 或改 Nginx，没有前置检查、没有爆炸半径、没有审批、没有回滚与验证。
3. **交易时段与事后举证**：交易时段内变更风险极高；事故结束后无法还原「谁在什么时候批准了什么、执行了哪一步、验证结果如何」。

DutyFlow 的答案是：**把 Runbook 写成可解析、可 dry-run、可审批、可回滚的代码；把交易时段变更冻结和四眼审批做成硬门禁；把每一步动作与验证结果写进可校验的审计链；事故结束自动生成回放与复盘证据包。**

## 2. 业务场景（演示主线）

演示环境：本地/云上的模拟行情服务 `market-query-svc`（合成数据）。

1. 盘前/盘中，`market-query-svc` 的 P99 延迟超过 800ms，Prometheus 触发 `HighLatency`，Alertmanager 回调 DutyFlow；
2. DutyFlow 建事故、去重、记录告警与时间线；值班人在控制台看到事故；
3. 值班人选择 Runbook `rollback-market-query` 生成 plan；
4. 若处于交易时段（09:15–11:30 / 13:00–15:00），系统提示需要 break-glass 双人审批；两名不同审批人批准后，才可执行；
5. 执行器通过 K8s RBAC `rollout undo` 回到上一稳定版本，并把 Nginx 切到维护页（或反向：先维护页再回滚）；
6. 验证器检查 rollout 状态、ready 副本、`/healthz` 与延迟恢复；验证失败自动执行回滚步骤；
7. 事故关闭，生成回放/复盘证据包；审计链校验通过；演示「篡改一条审计记录 → 校验失败并定位」；
8. 历史事故可回放：按时间轴重看「告警 → 审批 → 执行 → 验证 → 回滚」；
9. 额外演示：同组告警重复推送不重复建单；未审批直接执行被拒；自己审批自己的申请被拒；交易时段非 break-glass 被拒；并发重复执行只有一个成功。

## 3. 目标架构与组件分工

### 3.1 目标架构（M4–M6）

```text
                      ┌──────────────────────────────┐
                      │  Prometheus + Alertmanager   │  采集/规则/告警路由
                      └──────────────┬───────────────┘
                                     │ webhook (Bearer)
                                     ▼
 值班人浏览器 ──► Nginx (NodePort 8080 / Ingress) ──► DutyFlow API (FastAPI)
                                                         │
              ┌──────────────────────────────────────────┼─────────────────────┐
              ▼                                          ▼                     ▼
         MySQL 8.0                                   Redis 7              RabbitMQ
   事故/告警/时间线/审批/审计/Runbook运行      去重/锁/幂等/限流/状态    事故事件/通知/异步消费者
                                                         │
              ┌──────────────────────────────────────────▼─────────────────────┐
              │ K8s（云上 k3s 单节点公网演示；本地 3 节点 kubeadm 验证）        │
              │  - DutyFlow app（含 executor，使用最小权限 ServiceAccount）     │
              │  - market-query-svc（被测演示服务）                             │
              │  - nginx（Deployment + 配置 ConfigMap + reloader sidecar）      │
              │  - MySQL/Redis/RabbitMQ（StatefulSet + PVC；或宿主机 Docker）   │
              └────────────────────────────────────────────────────────────────┘
```

### 3.2 组件分工（必须说清每个组件为什么在这里）

| 组件 | 具体职责 | 为什么不是「为了用而用」 |
| --- | --- | --- |
| **Nginx** | ① 统一入口/反向代理（控制台、API、webhook）；② 执行器的止损动作之一：通过 ConfigMap 切换维护页/限流配置，由 reloader sidecar 热加载；③ M1 起就是唯一入口，app 不直接暴露 | 金融值班需要「快速降级/维护页」；Nginx 配置变更作为可审计动作，比手工改配置安全 |
| **MySQL 8.0** | 事故、告警、时间线、审计链、用户/角色、Runbook 运行记录、审批记录、通知记录等强一致数据 | 事故与审批是事务型数据，需要唯一约束与事务；审计链需要行锁串行保证不分叉 |
| **Redis 7** | 单用户会话（`dutyflow:session:<sid>`，M1.5）；告警去重 `SET NX EX`；事故状态/审批/执行幂等锁；限流；短期状态与去重窗口 | 重复告警的并发抢锁需要原子性；TTL 去重窗口比 DB 轮询简单可靠；会话放 Redis 让登出/改密即时失效；M4 执行锁防止重复执行 |
| **RabbitMQ** | 事件总线：`incident.created/acknowledged/resolved`、`notification.requested`；通知消费者（模拟值班群/邮件） | 预算内不用 Kafka；把「主流程」与「通知/审计投影」解耦；可演示消息幂等与重放 |
| **Docker** | 应用与演示服务镜像构建；M1–M3 的 Compose 一键环境；M4 将镜像导入 k3s/containerd | 保证「本地跑通 = 云上跑通」；镜像不可变，便于回滚 |
| **Kubernetes** | 运行 DutyFlow、`market-query-svc`、Nginx；ServiceAccount + RBAC 让执行器只能对指定 namespace 的 Deployment/ReplicaSet/ConfigMap 做受限操作；`rollout undo` 是真实止损动作 | K8s 原生回滚与声明式状态最适合「可回滚的止损」；RBAC 是「爆炸半径」的技术边界，不只是文档约束 |
| **Prometheus + Alertmanager** | 采集演示服务延迟直方图；`HighLatency` 规则（阈值 800ms、持续 30s）；Alertmanager 回调 DutyFlow webhook | 让事故来自真实告警而不是纯 curl；完整演示「监控 → 告警 → 事故」 |
| **Grafana / Loki** | Grafana 看板展示延迟与事故关联；Loki 聚合应用/执行器日志（可选） | 加分项，不作为主线；时间不够优先砍 |
| **ConfigMap / Nacos** | K8s ConfigMap 管 Nginx 配置、告警阈值、交易时段；Secret 管凭证；Nacos 作为配置中心扩展（可选） | 配置与代码分离；Nacos 是面试可讲的扩展方向，不阻塞主线 |
| **Vault / SealedSecrets** | 密钥管理；M1 用 `.env`，K8s 用 Secret；Vault/SealedSecrets 为安全加分项 | 不在 3 个月内上生产级 Vault；先做到密钥不进 Git、最小权限 |

### 3.3 数据模型演进

| 表 | 引入阶段 | 用途 |
| --- | --- | --- |
| `incidents` / `alerts` / `incident_events` / `audit_logs` | M1 | 事故、告警、时间线、全局审计链 |
| `notifications` | M2 | MQ 消费者落库的通知记录（幂等键唯一） |
| `users`（多角色） | M3 已完成（2026-12-24） | 角色（requester / approver / admin）与 RBAC；单用户登录、Redis 服务端会话与登录/登出审计已在 M1.5 落地（无独立 `sessions` 表） |
| `runbook_runs` | M3 已完成 | 处置计划：状态、预案快照与 sha256、dry-run plan、break-glass、审批/执行窗口与请求记录；执行结果/步骤表留给 M4 |
| `runbook_approvals` | M3 已完成 | 每条审批：run_id、approver、decision、note、时间；`(run_id, approver)` 唯一 |
| `freeze_overrides` | M3 已完成 | 交易时段冻结的人工覆盖：effective_date（PK，CST）、mode（force_frozen/force_open）、note、updated_by |
| `audit_chain_state` | M4 | 单行 `id=1, last_hash`，`SELECT ... FOR UPDATE` 串行化审计追加，防链分叉 |
| `schema_migrations` | M2 | 记录已执行的 `sql/00N_*.sql`；由 `scripts/migrate.py` 管理 |

迁移策略：M1 的 `sql/001_init.sql` 保留为初始 DDL；M2 起每次结构变更新增 `sql/00N_*.sql`，用 `scripts/migrate.py` 按序执行并登记；不手改已上线的表。

### 3.4 Runbook DSL 草案（M3 实现时以 schema 为准）

```yaml
name: rollback-market-query
version: 1
description: 行情查询延迟升高时回滚上一稳定版本，并在验证失败时尝试恢复
target:
  service: market-query-svc
  namespace: dutyflow-demo
  deployment: market-query-svc
preconditions:
  - type: deployment_ready
    min_ready_replicas: 1
  - type: change_freeze
    allow_break_glass: true
approval:
  required: 2
  roles: [approver]
  requester_cannot_approve: true
  expires_minutes: 30
blast_radius:
  allowed_namespaces: [dutyflow-demo]
  allowed_actions: [k8s.rollout_undo, nginx.enable_maintenance]
  max_replicas_changed: 0
plan:
  - id: check-rollout
    action: k8s.get_rollout
    params: { namespace: dutyflow-demo, deployment: market-query-svc }
  - id: undo
    action: k8s.rollout_undo
    params: { namespace: dutyflow-demo, deployment: market-query-svc }
  - id: enable-maintenance
    action: nginx.enable_maintenance
    params: { service: market-query-svc, message: "行情查询服务临时维护中" }
  - id: verify
    action: http.check
    params: { url: "http://market-query-svc:8000/healthz", expect_status: 200, max_p99_ms: 800, settle_seconds: 20 }
on_failure:
  - id: rollback
    action: k8s.rollout_undo
    params: { namespace: dutyflow-demo, deployment: market-query-svc, direction: rollback }
  - id: disable-maintenance
    action: nginx.disable_maintenance
    params: { service: market-query-svc }
```

DSL 只支持**白名单动作**；解析后生成 `plan` 给审批人预览，执行器不接受未经审批的任意 shell。

> **实现说明（2026-12-24，以 `app/runbooks.py` 与 `runbooks/*.yaml` 为准）**：实际落地的是精简后的 schema——`name/title/version/description/risk/destructive/service/preconditions[service_in|alertname_in|incident_not_resolved]/blast_radius/steps/verification/rollback`；动作白名单为 `k8s.get_rollout`、`k8s.rollout_undo`、`nginx.enable_maintenance`、`nginx.disable_maintenance`、`http.check`，`namespace` 固定 `dutyflow`、`deployment/upstream` 固定 `market-query-svc`；审批窗口 30 分钟、quorum 2 由 `.env` 的 `APPROVAL_TTL_SECONDS` / `APPROVAL_QUORUM` 控制；冻结窗口与 break-glass 规则已在 `app/services/change_window.py` 与 `runbook_workflow.py` 实现，覆盖存 `freeze_overrides`。

## 4. 阶段拆分与里程碑

> 节奏：每阶段结束必须有「可演示 + 可验收 + 已提交 + 证据留存」。验收不过，不进入下一阶段的新功能。

### M1｜最小闭环：告警 → 事故 → 去重 → 审计链（12/23–12/24，约 6h）

**状态（2026-12-23）**：M1 已在阿里云主机完成 Compose 云端验收（5 服务 healthy、`smoke_m1.py` 通过、审计链 valid，证据见 `docs/evidence/`）；M1.5 单用户登录、Redis 会话、登录/登出审计与值班台界面重做已完成本地验证与云主机验收（15 tests / smoke 10 步 / 公网浏览器实测，见 [M1.5-AUTH-UI.md](M1.5-AUTH-UI.md) 与 [evidence/M1.5-cloud-acceptance.md](evidence/M1.5-cloud-acceptance.md)）。

- 任务：git 仓库与文档；云主机采购/安全组；`docker compose up -d --build`；真 Redis/MySQL 验收；发两次告警；截图；本地 3 台 kubeadm 可选确认。
- 交付物：运行中的 `http://<IP>:8080`；`smoke_m1.py` 输出；`docker compose ps`；控制台列表/详情截图；`audit/verify` 输出。
- 验收：`python3 scripts/smoke_m1.py` 输出 `M1 SMOKE PASSED`；手动发两次相同告警第二次 `duplicate: true`；`/readyz` 的 `database` 与 `dedupe` 均为 `ok`；审计链 `valid: true`；`docker compose ps` 五个服务健康。
- 风险：云主机镜像/网络拉取慢；8080 安全组没开；MySQL 初始化未完成；`.env` 密码未改。

### M2｜真实告警与值班状态机（12/25–12/31，约 18h）

**状态（2026-12-24）**：M2 已完成并**云端验收通过**（`pytest` 39 passed；本地 `smoke_m2.py --skip-alert --skip-queue-check` 9/9；浏览器走通 open→ack→resolved 并留 8 张截图；云上 `442ba72`：9 服务 Up、迁移 001+002 applied、`smoke_m2.py` 12/12 `M2 SMOKE PASSED`，真实告警 27.1s 建单、告警恢复、通知幂等、审计 entries=26，公网独立复核通过；云端浏览器人工验收 4 张截图 `docs/evidence/ui/cloud-m2/` 已回传；记录见 [evidence/M2-cloud-acceptance.md](evidence/M2-cloud-acceptance.md)，部署步骤见 [M2-ALERT-ACTION.md](M2-ALERT-ACTION.md) 第 9 节）。

**目标**：不再只靠 curl 模拟，让 Prometheus/Alertmanager 真正触发事故；事故可确认/解决；RabbitMQ 进入主链路。

- 任务：
  1. 新增 `demo/market-query-svc`（FastAPI，合成行情）：`/metrics`、`/healthz`、`/quote`、`/admin/latency?ms=`；Prometheus 直方图 `http_request_duration_seconds`。
  2. Compose 增加 `prometheus`、`alertmanager`、`market-query-svc`；规则 `HighLatency`（P99 > 800ms 持续 30s）；Alertmanager webhook 指向 Nginx 并带 Bearer token。
  3. 事故状态机：`open → acknowledged → resolved`；`POST /api/v1/incidents/{id}/acknowledge`、`POST /api/v1/incidents/{id}/resolve`；记录 ack/resolve 时间、actor、note；时间线与审计追加 `incident.acknowledged` / `incident.resolved`；UI 按钮与表单。
  4. 处理 resolved 告警：更新 `alerts.status`、写 `alert_resolved` 事件；**事故关闭仍由值班人显式 resolve**（避免告警自动关闭掩盖问题）。
  5. RabbitMQ：`dutyflow.events` exchange + `incident.events` / `notifications` 队列；发布 `incident.created/acknowledged/resolved`；独立消费者 `app/workers/notifier.py` 写入 `notifications`（幂等键唯一）并打印模拟值班群通知；消费者可重启后继续消费。
  6. 迁移：引入 `scripts/migrate.py` + `sql/002_*.sql`（notifications 等）；`tests/` 增加状态机、MQ 幂等、resolved 处理用例。
   - 身份：**已改为直接取登录会话（`user:<username>`），不引入 `X-Actor` 请求头**（M1.5 登录先于 M2 落地）；M3 再扩展多角色 RBAC。
- 验收：注入延迟 → 30–60s 内 Prometheus 告警 → Alertmanager 回调 → 自动建单；控制台确认 → 解决；审计链含 created/acknowledged/resolved；重复告警不重复建单且通知消费者只落一条；告警恢复只更新告警状态、不自动关单；停掉消费者再启动，消息不丢（或重复可幂等去重）。
- 风险：Compose 资源占用上升（4C8G 更稳）；Alertmanager 配置/时区；MQ 发布与 DB 事务不一致（M2 先 best-effort + 幂等消费者，M5 可加 outbox）；时间有限可把真实告警放 M2 后半，先做状态机。
- 砍单顺序：先砍 MQ 消费者落库（保留日志消费者）→ 再砍真实 Prometheus（回到模拟告警），但状态机与审计必须保留。

### M3｜Runbook DSL、登录/RBAC、四眼审批与交易时段冻结（12/24–12/25，已完成云端验收；原计划 1/1–1/12）

**状态（2026-12-25）**：**已完成云端验收**——本地 `pytest` 51 passed、`scripts/validate_runbooks.py` 校验 3 个预案通过、本地 `smoke_m3.py` 14/14 `M3 SMOKE PASSED`、11 张界面截图（`docs/evidence/ui/m3-*.png`）审阅通过；云上 `931597f`（`app.css?v=8`）：9 服务、迁移 001–003、固定演示账号可用，用户完成 9 步人工验收，助手以无头浏览器自动重放 12 步（冻结覆盖 → 生成计划 → 四眼 0/2→1/2→2/2 → 请求执行 → 清除覆盖恢复冻结）并留存 12 张截图 `docs/evidence/ui/cloud-m3/` + `capture-report.json`，审计链 `valid=true entries=115`，记录见 [evidence/M3-cloud-acceptance.md](evidence/M3-cloud-acceptance.md)；`M3-*` 终端证据（smoke/compose/healthz/readyz/validate/users/app 日志）已回传归档。实际落地：多角色 RBAC（requester/approver/admin）、3 个内置预案与动作白名单、dry-run 计划（快照+sha256）、四眼审批（自审禁止/一人一票/30 分钟窗口/过期惰性判定/驳回）、交易时段冻结（CST 09:15–11:30、13:00–15:00 + 人工按日覆盖）、break-glass（须写原因且仍双人审批）、`/runbooks` `/runbook-runs/{id}` `/approvals` 页面与移动端适配；**执行请求只落库（`execution_requested`），真实 K8s/Nginx 动作留给 M4；本阶段计划/审批不发 MQ**；未做 CSRF token/登录限速（保留到 M6 安全收尾）。

**目标**：把「人肉操作」变成「可审阅计划 + 硬门禁审批」；这是项目最核心的差异化。

- 任务：
  1. 身份与权限：在 M1.5 单用户登录（`opsadmin` + PBKDF2 + Redis 服务端会话 + 登录/登出审计）基础上扩展 `users`（`requester` / `approver` / `admin`）与 RBAC；`scripts/seed_users.py` 创建演示账号（`oncall`、`approver1`、`approver2`）；审批/执行 API 按角色鉴权，控制台继续要求登录。
  2. Runbook 加载与校验：`runbooks/*.yaml`；Pydantic schema；`scripts/validate_runbooks.py`；启动时加载并暴露目录；非法动作/越界 namespace 直接拒绝。
  3. Plan 与 dry-run：`POST /api/v1/incidents/{id}/runbooks/{name}/plan` 生成 `runbook_runs`（状态 `planned`）；展示每步动作、目标、爆炸半径、预计影响；不产生副作用。
  4. 审批：`POST /api/v1/runbook-runs/{id}/request-approval`（申请人）；`POST /api/v1/runbook-runs/{id}/approve` / `reject`；硬规则：申请人不能审批自己的申请；必须 2 名不同 `approver`；`(run_id, approver)` 唯一；审批有效期 30 分钟；审批人不能是同一人重复点两次；全部通过后状态 `approved`；拒绝后 `rejected`。
  5. 交易时段变更冻结：默认 `Asia/Shanghai` 周一至周五 09:15–11:30、13:00–15:00；冻结时段内 destructive 动作必须 `break_glass=true` + 理由 + 2 名审批人；节假日/调休先用配置表覆盖（不接外部日历）；`/api/v1/config/change-window` 可查当前是否冻结；UI 明显提示。
  6. 审计：`runbook.planned`、`approval.requested`、`approval.approved`、`approval.rejected`、`runbook.execution_requested` 等；审批快照写入 run 记录，防事后改 Runbook 抵赖。
  7. 测试：自审批 403/400；同一审批人两次只算一票；冻结时段无 break-glass 拒绝；有 break-glass + 2 票通过；过期审批不可用；并发审批/重复请求只有一个结果。
- 验收：演示账号登录；生成 rollback 计划；`oncall` 申请，`approver1` 批准后仍不可执行，`approver2` 批准后才 `approved`；`oncall` 试图自批被拒；交易时段不填 break-glass 原因被拒；审计链可校验；无审批直接调用执行接口返回 409/403。
- 风险：认证/会话安全细节；时间被登录/模板拖慢；**不要做 OAuth/短信/复杂 RBAC**，本地账号 + 三种角色足够；Runbook DSL 先只支持 2 个动作（rollout undo、Nginx 维护页）。
- 砍单顺序：先砍 break-glass 的 UI（保留 API/配置）→ 再砍审批过期自动失效（保留手动过期）；四眼、自审批禁止、冻结硬门禁不能砍。

### M4｜K8s/Nginx 真实执行器、RBAC 与并发安全（12/25–12/28，约 38h；已完成云端验收）

**目标**：审批通过后真的能止损，并且**只能**在爆炸半径内、可验证、可回滚、审计不分叉。

**状态（2026-12-28，云端验收通过）**：代码、测试（**141 passed**）、本地页面（14 张 `m4-*.png`）与云端部署均已完成；**云上 `109ac6b` 验收通过**——`m4_k8s_prepare.sh` PASS=16 FAIL=0、`smoke_m4.py` 10/10 `M4 SMOKE PASSED`（run=20261228070430）、用户实操与助手无头 Edge 20 步公网重放（run 12/13 打开/关闭维护页）通过，20 张截图见 `docs/evidence/ui/cloud-m4/`，审计链 entries=239，记录见 [evidence/M4-cloud-acceptance.md](evidence/M4-cloud-acceptance.md)，当天 E1–E11 故障与修复见 [M4-CLOUD-INCIDENT-REVIEW.md](M4-CLOUD-INCIDENT-REVIEW.md)。**实际采用「回退路线 + 简化」**：Compose 控制面（app/nginx/notifier/MySQL/Redis/RabbitMQ/Prometheus/Alertmanager/演示版 market-query-svc）不动，云上单节点 k3s 只跑执行面（`market-query-svc` NodePort 30002、`market-entry`（Nginx + reloader）NodePort 30080、`executor` 单副本 Recreate）；MySQL/Redis 由 Compose 绑 `10.0.2.1` 私网供执行器访问；`runbook_run_steps` 已建；`audit_chain_state` 单行 + `SELECT ... FOR UPDATE`（20 并发压测）；`http.check` 增加 `max_duration_ms`/`attempts`/`interval_ms`；新增 `close-maintenance-page` 预案（共 4 个）；本地 kubeadm 多节点与 StatefulSet 未使用（按砍单顺序）；`61adc18` 登录页/文案更新待重建 app 后上云。详见 [M4-EXECUTOR.md](M4-EXECUTOR.md) 与 [M4-K3S-INSTALL.md](M4-K3S-INSTALL.md)。

- 部署路线：
  - **主路线（公网演示）**：阿里云主机装单节点 **k3s**（`--disable traefik`，用自带 Nginx）；MySQL/Redis/RabbitMQ 用 StatefulSet + k3s `local-path` PVC；DutyFlow、`market-query-svc`、Nginx 用 Deployment/Service；Nginx 用 NodePort 8080（或 hostPort）。
  - **加分路线**：同一套 `deploy/k8s/overlays/local` 部署到本地 3 节点 kubeadm（验证多节点调度、PVC/节点选择、RBAC），不作为阻塞。
  - **卡住时的回退**：k3s 只跑应用面（DutyFlow、`market-query-svc`、Nginx、executor），MySQL/Redis/RabbitMQ 留在宿主机 Docker Compose（绑定私网 IP，安全组不放行）；公网仍可演示 K8s 执行；本地 kubeadm 仅作验证。
  - 镜像：`docker build` → `docker save` → `k3s ctr images import`（云）/ `ctr -n k8s.io images import`（本地各节点），`imagePullPolicy: IfNotPresent`；若已有阿里云 ACR 个人版可改推送，非必须。
- 任务：
  1. `deploy/k8s/`：Namespace、ConfigMap、Secret、StatefulSet/PVC（数据面）、Deployment/Service、Nginx + reloader sidecar、ServiceAccount/Role/RoleBinding、NetworkPolicy（可选）。
  2. Nginx 配置：`upstream app:8000`、`upstream market-query-svc:8000`；`maintenance.conf` 控制维护页/降级；reloader sidecar 每 2s 对比 ConfigMap 内容并 `nginx -s reload`；执行器只 patch 该 ConfigMap。
  3. 执行器（`app/executors/k8s.py`、`app/executors/nginx.py`）：使用 in-cluster ServiceAccount + `kubernetes` Python client；白名单动作：`k8s.get_rollout`、`k8s.rollout_undo`、`nginx.enable_maintenance`、`nginx.disable_maintenance`、`http.check`；**不做任意 exec/shell**。
  4. RBAC 最小权限：仅目标 namespace 的 `deployments`（get/patch）、`replicasets`（get/list）、`pods`（get/list）、`configmaps`（get/patch）、`events`（list）；禁止 secrets 读取、禁止 cluster-admin、禁止跨 namespace。
  5. 执行状态机：`approved → executing → verifying → succeeded / failed / rolled_back`；Redis 锁 + DB 条件更新防并发执行；每一步写 `runbook_run_steps`（或事件/审计）与验证结果；失败触发 `on_failure` 回滚步骤，回滚结果也审计。
  6. 审计链并发安全：新增 `audit_chain_state`；`append_audit` 在事务内 `SELECT ... FOR UPDATE` 取 last_hash 再追加；并发压测（如 20 个并发 webhook/审批）校验链不 fork、`audit/verify` 仍 valid。
  7. 验证器：`http.check` 轮询 `/healthz` 与延迟指标；`k8s` rollout 状态与 ready 副本；记录验证样本与耗时；失败阈值可配置。
  8. 测试：无审批执行拒绝；越界 namespace/动作拒绝；并发执行只成功一次；rollout undo 后 revision 回退；模拟验证失败触发回滚；审计链并发测试。
- 验收：从真实告警建单 → 计划 → 双人审批（含交易时段 break-glass）→ 执行 `rollback-market-query` → K8s revision 回退且 ready 恢复 → Nginx 维护页开启/关闭 → 验证通过 → 审计链 valid；故障演练：让验证失败，确认自动回滚并记录 `rolled_back`；并发两个执行请求只有一个成功。
- 风险：K8s 学习曲线与时间（最大不确定性）；本地 4C4G 内存紧；k3s 与 Docker/端口冲突；镜像导入麻烦；RBAC 过宽或过窄；回滚验证误判。
- 砍单顺序：先砍本地多节点验证 → 再砍 Nginx 维护页动作（保留 rollout undo）→ 再砍 StatefulSet（回退宿主机数据面）→ 保留 RBAC + rollout undo + 验证 + 审计并发。

### M5｜事故回放、复盘生成与证据导出（1/11–1/25，约 24h）

**状态（2026-12-29）：已完成云端验收。**

- 已落地：回放五层时间线（事件/审批/执行/治理/审计，UTC + CST 双时区，只读不重新执行）、纯前端播放器（上一步/播放/下一步/显示全部/层过滤/键盘/点击跳转/无 JS 降级）、复盘台账 `/replay`、人工复盘 5 字段（缺失标「待补充」不编造；仅 requester/admin 可写；写 `postmortem.updated` 审计、无变化不写）、Markdown 8 节、证据包 7 文件 + `manifest.json`（逐文件 SHA-256、`bundle_sha256`、`manifest_sha256`、`audit_valid_at_export`、`broken_at`）、导出时重校验整链 + 导出记录 + `evidence.exported` 审计、篡改后 `invalid+broken_at`、状态行缺失 `audit_append_skipped`；新增 `app/services/{replay,postmortem,evidence}.py`、`app/api/replay.py`、`app/timeutil.py`、`sql/005`（`incident_postmortems`、`evidence_exports`）、`templates/{replay,replay_index}.html`、`scripts/smoke_m5.py`、`tests/test_m5_replay.py`；
- 验证：`pytest` **154 passed**（M5 13 例）；本地 `smoke_m5.py` 10/10（`M5 SMOKE PASSED`，两轮：incident #1 成功链路 + 自动挑选 #3 failed 链路）；11 张 `docs/evidence/ui/m5-*.png`（台账、回放 step / audit 层、复盘、证据包、只读复盘、移动端）审阅通过；文档 [M5-REPLAY-POSTMORTEM.md](M5-REPLAY-POSTMORTEM.md)；**2026-12-29 云上验收**：云上 `a3e0865`（仅重建 `app` + 重启 `nginx` + 迁移 005；升级前备份 `/opt/dutyflow-backup/dutyflow-m4-20261229-1000.sql`）；`smoke_m5.py` 10/10 `M5 SMOKE PASSED`（事故 14；回放 90 = 叙事 59 + 审计 31；复盘补齐；JSON `EV-20261229-EAB34A` / ZIP `EV-20261229-4DF870`；audit entries=247）；助手无头 Edge 13 步公网重放通过（含一次真实复盘编辑，`postmortem.updated` +1，审计 259→260、本事故 34→35；复核 entries=264、整链 valid），13 张截图与 `capture-report.json` 存 `docs/evidence/ui/cloud-m5/`；记录见 [evidence/M5-cloud-acceptance.md](evidence/M5-cloud-acceptance.md)；
- 未做/遗留：`M5-*` 5 个主机证据（smoke、compose ps、app 日志、healthz/readyz）已于 2026-12-29 10:37 CST 回传归档为 `docs/evidence/M5-*`（核验见验收记录 §6.1）；M5 不改 k3s 清单、无新服务/端口/环境变量；无改动保存复盘的 notice 文案（仍写「追加 postmortem.updated 审计」）为已知小项；
- 砍单未触发：动画播放、ZIP、回放 API/Markdown/证据校验均保留；

**目标**：把「事故过程」变成可重看、可导出、可校验的证据资产；这是面试展示的收尾高光。

- 任务：
  1. 回放数据：按事故聚合 `incident_events` + 审批记录 + `runbook_runs` + 每步结果/验证样本 + 审计记录，生成有序时间轴（UTC + Asia/Shanghai 双显示）。
  2. 回放 API/页面：`GET /api/v1/incidents/{id}/replay`；`/incidents/{id}/replay` 逐步播放/上一步下一步（纯前端 JS，无额外框架）；明确标注「回放是记录重放，不是重新执行」。
  3. 复盘生成：`GET /api/v1/incidents/{id}/postmortem.md`（或下载包）自动填充：摘要、影响、时间线、根因（人工填写/模板）、处置动作、验证证据、回滚情况、改进项；缺项显式标注 `待补充`，不编造。
  4. 证据包导出：`GET /api/v1/incidents/{id}/evidence` 返回 JSON + Markdown（含事件、审批、Runbook 快照、审计链哈希与 `audit/verify` 结果、验证样本）；`evidence_manifest` 记录各文件 SHA-256；可选 zip。
  5. 完整性：导出时重新校验审计链并写入 `audit_valid_at_export`；篡改后导出会标记 `invalid` 并给出 `broken_at`；测试覆盖。
- 验收：用 M4 演练事故生成一份完整回放与复盘包；时间线与审计一致；导出后修改一条审计数据，重新校验能定位异常；Markdown 可直接作为作品集附件。
- 风险：时间不足；回放与审计数据不一致；前端复杂化。砍单顺序：先砍动画播放（静态时间轴）→ 再砍 zip（保留 JSON/Markdown）→ 保留回放数据 API + 复盘 Markdown + 证据校验。

### 缓冲｜春节（2/8–2/14）

- 不排新功能；只做：M4/M5 遗留 bug、文档、截图、视频素材、简历初稿；如前面顺利，可补 Grafana/Loki 或本地多节点 K8s 证据。

### M6｜演示收尾、云上最终形态与求职材料（2/15–2/20，约 15h）

**目标**：2/20 前形成完整作品包；3 月直接投递。

**状态（2026-12-30）：已完成云端验收。** 演示收尾包在本地完成并验证（177 passed）；云上同步到 `2809470` 后 `bash scripts/demo_reset.sh --yes` 第四次成功，A/B/C 基线就绪（云上事故 `INC-20261230-2FF4FA` / `34A1EE` / `8F83A6`，审计链 41 条 valid，入口 `v1-good`），8 个主机证据与 16 张只读公网重放截图已归档，记录见 [evidence/M6-cloud-acceptance.md](evidence/M6-cloud-acceptance.md)。剩余：录屏、安全组收紧、`git tag v1.0`、简历定稿。

- **已完成**：`scripts/reset_demo.py`（清 11 表 + 审计链归零 + 清 Redis `dutyflow:*`/RabbitMQ/演示延迟；`--yes`/`--dry-run`/`--clean-only`/`--skip-*`）、`scripts/demo_seed.py`（真实业务路径造 A 已恢复 / B 待审批 / C 自动回滚+恢复；Alertmanager 临时静默 + 等待告警清空 + 超时兜底 + `finally` 复位）、`scripts/demo_reset.sh`（清空+造数一键；`--clean-only`/`--seed-only`）、`scripts/backup_mysql.sh` / `restore_mysql.sh`（校验 dump 完整/表数量/SHA-256、不自动清理旧备份；恢复前自动备份、恢复后健康校验）、`tests/test_m6_{demo_reset,demo_seed,demo_seed_e2e}.py` 23 例（全量 **177 passed**；含 FakeWorld+FakeKubectl 全链路内存端到端 2 例）、`docs/M6-DEMO-PLAYBOOK.md`（基线/分镜/备份恢复/安全组/云端上线/排障）、`docs/POSTMORTEM_SAMPLE.md`、`docs/portfolio/{ONE-PAGER,RESUME-BULLETS,INTERVIEW-QA}.md`、`.github/workflows/tests.yml`（pytest 3.11/3.12 + runbook 校验 + `bash -n` + `py_compile`）；M5 复盘 Markdown §5.3 表格截断 bug 修复并加回归；README/ROADMAP 已更新。
- **已完成（2026-12-30）**：云上同步到 `2809470`（首跑/二次重跑暴露的 A 步断言误判与 C 步入口探测崩溃均已修复，失败证据留档本地 `.preview/m6-*-run-failed/`；第三次重跑因云上仍在新旧代码 `b3afdc5` 上复现同一崩溃，改用本地增量 bundle 同步）→ `demo_reset.sh --yes` 第四次成功（约 2 分钟，stamp `261230022557`；清空 3 事故/3 告警/39 审计/4 Redis 键并把审计链归零，重建 A 已恢复 `INC-20261230-2FF4FA` + `EV-20261230-CAB596` ZIP、B 待处置 0/2 待审批 `INC-20261230-34A1EE`、C 处理中自动回滚+恢复 `INC-20261230-8F83A6` + `EV-20261230-C54768` JSON；核对 3/1/1/1、审批队列 `[1,0,0,3]`、审计链 41 条 valid、入口 200 `v1-good`、临时覆盖/静默已清）→ 采集 `M6-*` 8 个主机证据并回传 → 助手无头 Edge 16 步只读公网重放 `docs/evidence/ui/cloud-m6/`（`consoleIssues=[]`、仅登出后守卫探测预期 401）→ 公网独立复核 → 写 `docs/evidence/M6-cloud-acceptance.md`；M6 未改 k3s 清单、无 rebuild/迁移/新服务/新端口。
- **待执行（下一步）**：录 5–8 分钟演示视频（先 `bash scripts/demo_reset.sh --yes` 再按 `docs/M6-DEMO-PLAYBOOK.md` 第 4 节分镜）→ 安全收尾（删 HTTP 80、SSH 22 限源，改前另开 SSH 验证；Nginx `limit_req` 可选）→ `git tag v1.0` → 简历定稿。

- 任务：
  1. 云上最终形态：k3s（主）或 Compose（回退）稳定运行；固定演示账号/数据；一键重置演示数据脚本（`scripts/reset_demo.py`，防止演示前数据被玩坏）；备份/恢复 MySQL 演练（`scripts/backup_mysql.sh` + 恢复验证）。
  2. 监控：Prometheus 抓取 app/demo/nginx（或 node）基础指标；Grafana 看板可选；Loki 可选；至少保留 Prometheus 告警与 Grafana 截图（若有）。
  3. 安全收尾：改所有默认密码；`.env`/Secret 不入库；安全组最小开放；Nginx 只暴露 8080；如时间允许给控制台加基础限流（Nginx `limit_req`）；备份脚本。
  4. 文档与作品集：README 精修（架构图、截图、演示 GIF/视频链接、验收记录、已知限制、面试讲法）；`docs/evidence/` 归集；`docs/POSTMORTEM_SAMPLE.md`；简历 3–4 条 bullet；项目一页纸。
  5. 演示视频：5–8 分钟，按第 10 节脚本录制；1080p 或至少清晰录屏 + 口播/字幕。
  6. 面试准备：第 10 节问题清单，每题 1 分钟口述；能现场打开公网地址演示；准备 2 个失败/取舍故事（如 MQ 重复消费、K8s 回滚验证失败、预算砍需求）。
  7. 仓库卫生：`git tag v1.0`；README 不放密钥；清理调试文件；CI（GitHub Actions：pytest；可选 build image）。
- 验收：公网可打开；演示脚本一次通过；视频链接可访问；简历/README/证据包齐全；2/20 前完成。
- 砍单顺序：Grafana/Loki（已砍）→ 视频字幕 → 录屏；备份/恢复脚本与 CI 已做；公网稳定、演示脚本一次通过、回放/复盘、审计校验、文档与简历不可砍。

## 5. 总验收：怎么算「做成了」

### 5.1 功能验收（逐条可演示）

- [ ] 真实 Prometheus 告警 → Alertmanager → DutyFlow 自动建事故；
- [ ] 同组告警重复推送不重复建单、不重复通知；
- [ ] 事故可确认/解决，时间线、审计链完整；
- [ ] Runbook 计划可预览；申请人不能自批；必须 2 名不同审批人；
- [ ] 交易时段无 break-glass 被拒；有 break-glass + 双人审批才可执行；
- [ ] 审批后执行 K8s rollout undo + Nginx 维护页切换，验证通过；
- [ ] 验证失败自动回滚并记录；越界动作/namespace 被拒；并发执行只成功一次；
- [ ] 审计链在并发下不分叉；篡改后校验失败并定位 `broken_at`；
- [ ] 事故回放、复盘 Markdown、证据包导出；
- [ ] 云上公网可访问；`smoke_m1.py` 和最终演示脚本通过。

### 5.2 作品集证据（`docs/evidence/`）

| 证据 | 内容 | 阶段 |
| --- | --- | --- |
| 架构图 | M1 Compose 与 M4 K8s 各一张 | M1/M4 |
| 截图 | 登录页、事故台、事故详情、404、移动端（M1.5 已存 `docs/evidence/ui/`）；M2 处置态已存 `docs/evidence/ui/m2-*.png`；M3 预案库/计划详情/审批队列已存 `docs/evidence/ui/m3-*.png`；云端 M3 12 张验收截图与 `capture-report.json` 已存 `docs/evidence/ui/cloud-m3/`；**M4 执行页（已完成/已自动回滚止损/执行失败/待执行/已通过但冻结/待审批）、审批队列（审批人/管理员/移动端）、控制台、预案库、事故详情、移动端共 14 张已存 `docs/evidence/ui/m4-*.png`**；云端 M4 20 张验收截图与 `capture-report.json` 已存 `docs/evidence/ui/cloud-m4/`；**M5 回放台账、回放逐步/审计层、复盘、证据包、只读复盘与移动端共 11 张已存 `docs/evidence/ui/m5-*.png`**；云端 M5 13 张验收截图与 `capture-report.json` 已存 `docs/evidence/ui/cloud-m5/`；**M6 演示基线 16 张只读公网重放（登录页、控制台、审批队列、复盘台账、A/B/C 三事故、回放步进/审计层、复盘与证据包、只读复盘、移动端）与 `capture-report.json` 已存 `docs/evidence/ui/cloud-m6/`**；Grafana（可选） | M1–M6 |
| 终端输出 | `smoke_m1.py`、`pytest`、`docker compose ps`、`kubectl get pods`、`audit/verify` | 各阶段 |
| 录屏 | 5–8 分钟完整演示（脚本与分镜已就绪：`docs/M6-DEMO-PLAYBOOK.md`；**待录**） | M6 |
| 复盘样例 | 一次演练事故的 Markdown/JSON 证据包（**已产出**：`GET /postmortem.md` + 证据包 JSON/ZIP，manifest 与哈希校验见 [M5-REPLAY-POSTMORTEM.md](M5-REPLAY-POSTMORTEM.md) 第 5 节；云端样例为事故 14 `INC-20261228-8FD3C6`：`EV-20261229-EAB34A` JSON / `EV-20261229-4DF870` ZIP，复盘已完成；M6 演示基线样例为事故 A `INC-20261230-2FF4FA`（`EV-20261230-CAB596` ZIP，复盘已完成）与事故 C `INC-20261230-8F83A6`（`EV-20261230-C54768` JSON，待补充 3 项）；Markdown 样例已归档 [POSTMORTEM_SAMPLE.md](POSTMORTEM_SAMPLE.md)（M5 表格修复后重取）） | M5/M6 |
| 文档 | README、ROADMAP、DAY1、TECH-STACK、M1.5-AUTH-UI、M2-ALERT-ACTION、M3-RUNBOOK-APPROVAL、M4-EXECUTOR、M4-K3S-INSTALL、M4-CLOUD-INCIDENT-REVIEW、M4 云端验收记录、M5-REPLAY-POSTMORTEM、M5 云端验收记录、M6-DEMO-PLAYBOOK、M6 云端验收记录、POSTMORTEM_SAMPLE、portfolio/（一页纸、简历 bullet、面试问答） | 全程 |
| 简历 | 3–4 条 bullet + 项目一页纸（**已产出**：`docs/portfolio/RESUME-BULLETS.md`、`ONE-PAGER.md`；面试问答见 `INTERVIEW-QA.md`；投递前按岗位微调） | M6 |

## 6. 主要难点与风险

| 风险 | 触发信号 | 应对 |
| --- | --- | --- |
| K8s 拖垮进度 | M4 第 5 天仍无法稳定部署/回滚 | 立刻启用回退：k3s 应用面 + 宿主机数据面；砍本地多节点；只保留 rollout undo + 验证 + RBAC |
| 时间不够 | 周验收未通过 | 按每阶段「砍单顺序」砍；保 M1–M4；M5 砍动画播放/zip（本次未触发，均已保留）；M6 砍 Grafana/视频字幕 |
| 云预算超支 | 账单 > 200 元/月 | 不买 ACK/RDS/Redis/Kafka；4C8G 轻量或 ECS 经济型；月付；夜间可停机（但演示前保持运行）；不买域名 |
| 本地 4C4G 内存紧 | Pod Pending/OOM | 本地只跑核心；不跑全家桶监控；MySQL 限制 `innodb_buffer_pool_size`；必要时只用本地集群做 manifests 验证 |
| 认证/安全漏洞 | 自审批绕过、会话伪造、RBAC 过宽 | 服务端硬校验，不信任前端；审批人从 session 取；RBAC 只给目标 namespace 最小权限；测试覆盖越权；演示账号非真实密码 |
| 审计链并发分叉 | 并发后 verify 失败/多尾 | M4 改 `audit_chain_state` 行锁；并发测试；executor 单实例/Redis 锁；失败告警 |
| MQ 消息丢失/重复 | 通知缺失或重复 | 消费者幂等键唯一；M2 best-effort + 手动重放；M5 可选 outbox；演示时说明取舍 |
| 数据合规 | 出现真实客户/券商数据 | 全部合成数据；不连实习单位；截图前检查；README 声明 |
| 范围膨胀 | 想做 AIOps/多租户/全链路可观测 | 明确非目标；M6 前不加新模块；所有新想法写 backlog 不进主线 |
| 依赖/网络慢 | pip/docker/k3s 下载卡住 | 用 `uv` 装 Python 依赖；云主机选带 Docker 镜像；重试/换源；卡 20 分钟先记录并继续可并行的文档/代码 |
| 动力/节奏 | 连续 3 天无进展 | 每天只定 1 个可验收小目标；卡住 20 分钟发输出求助；周日 30 分钟复盘调整 |
| 演示环境被玩坏 | 数据混乱/密码丢失 | `reset_demo.py` 重置；mysql 备份；密钥记录在密码管理器；演示前 1 天冻结改动 |

## 7. 需要的技能（按阶段补）

| 技能 | 用到哪 | 学习方式 |
| --- | --- | --- |
| Linux / SSH / 防火墙 / 进程与端口 | 全程 | 每次排障记录命令与原因 |
| Git / GitHub | 全程 | 每阶段至少一次 commit/tag；不提交 `.env` |
| Docker / Compose | M1–M3 | 会看 `docker compose ps/logs/exec`；理解 network/volume/healthcheck |
| MySQL | M1–M4 | 建表、唯一约束、事务、`SELECT ... FOR UPDATE`、慢查询/备份 |
| Redis | M1–M4 | `SET NX EX`、TTL、锁、幂等；理解与 DB 双写的一致性边界 |
| Nginx | M1/M4 | 反向代理、upstream、ConfigMap 热加载、限流/维护页 |
| Python / FastAPI / Pydantic / SQLAlchemy | M1–M5 | 边做边学；能讲清路由、依赖注入、事务边界、测试 |
| K8s | M4 | Deployment/Service/ConfigMap/Secret/ServiceAccount/RBAC/rollout/StatefulSet/PVC；`kubectl get/describe/logs/rollout` |
| Prometheus / Alertmanager | M2 | 指标类型、PromQL 基础、告警规则、webhook 接收器 |
| RabbitMQ | M2 | exchange/queue/routing key、ack、幂等消费 |
| 安全 | M3–M6 | 密码哈希、会话、CSRF/SameSite、最小权限、密钥管理、审计链边界 |
| 写作与表达 | M5–M6 | 复盘模板、README、5 分钟演示、STAR 讲法 |

> 你现在的短板是「只系统学过 Python」，但这套项目不要求先成为 K8s 专家：M1–M3 先把 Python/MySQL/Redis/Nginx 闭环做扎实，M4 在已有集群上练 K8s。每阶段只需要「能讲清本阶段用到的 5 个概念」。

## 8. 云端部署方式（分阶段）

- **M1–M3**：阿里云 1 台 4C8G 轻量/ECS（Rocky 9 或 Ubuntu 22.04），Docker + Compose；安全组只开 22、8080；域名/SSL 不做，用 `http://<公网IP>:8080`；MySQL/Redis/RabbitMQ 只绑 `127.0.0.1`。M3 已在 Compose 上完成多角色/审批/冻结（不新增服务）；M4 起迁 K8s。
- **M4–M6 主路线**：同机装单节点 k3s（停掉 Compose 的 app/nginx，避免端口冲突；数据面可先留宿主机或迁 StatefulSet）；Nginx NodePort 8080；镜像本地导入；如 k3s 资源紧张，先只把 app/demo/nginx/executor 放 K8s。
- **本地 3 台 Rocky kubeadm**：用于 M4 manifests 验证、多节点调度、RBAC 练习；保持 swap 关闭；不开公网；不跑完整监控。
- **不买**：ACK、RDS、云 Redis、Kafka、域名、CDN、WAF；预算优先保证云主机稳定运行到 3 月面试。
- **安全组**：22（最好限制来源 IP）、8080；80/443 以后需要再说；**永不**开放 3306/6379/5672/15672/6443。

## 9. 非目标（明确不做，防范围膨胀）

- 不接入真实交易/行情/券商系统，不使用实习单位任何数据、内网、截图；
- 不做多租户、计费、复杂组织架构；
- 不做 AI 自动修故障/AIOps 根因引擎；AI 只做辅助摘要/建议（可选）；
- 不做 PagerDuty 式电话/短信/排班；通知只做模拟（日志/站内记录/可选 webhook）；
- 不做生产级高可用（MySQL 主从、Redis Sentinel、K8s 多副本 HA 均不作为 3 个月目标）；
- 不追求全量可观测性；Grafana/Loki 是加分项，可砍。

## 10. 作品与面试展示

### 10.1 简历 bullet 草稿（数字待实测后填）

- 设计并实现面向金融值班的 Runbook 应急平台 **DutyFlow**（Python/FastAPI + MySQL + Redis + RabbitMQ + Nginx + Docker + K8s），打通「Prometheus 告警 → 事故 → 双人审批 → K8s/Nginx 止损 → 验证 → 回放复盘」全链路。
- 针对重复告警与并发建单，采用 Redis `SET NX EX` 去重 + MySQL 唯一约束兜底，验收脚本验证重复告警不重复建单、并发冲突返回 409；审计链采用 SHA-256 hash chain 与数据库行锁，支持并发追加与篡改定位。
- 设计 Runbook DSL 与四眼审批/交易时段冻结门禁：白名单动作、审批快照、30 分钟有效期、申请人不可自批；执行器基于 K8s ServiceAccount + RBAC 仅能操作目标 namespace 的 Deployment/ConfigMap，验证失败自动回滚。
- 在阿里云 4C8G 主机上以 k3s/Compose 自建部署，完成 Nginx 入口、StatefulSet 数据面、Prometheus/Alertmanager 告警闭环与演练；本地 3 节点 kubeadm 验证多节点部署。

> 不要写「精通 K8s」「高并发」这类无法举证的话；面试官问数字时，用验收脚本、截图与审计输出回答。

### 10.2 演示视频脚本（5–8 分钟）

1. **0:00–0:40 问题与定位**：金融值班三个断点（去重、受控止损、交易时段/举证）；一句话 DutyFlow；
2. **0:40–1:40 告警到事故**：Prometheus 触发 → Alertmanager → 事故台出现；重复告警不重复建单；
3. **1:40–2:00 审计链**：打开详情页；`audit/verify` 通过；
4. **2:00–4:00 审批门禁**：生成 Runbook plan；`oncall` 申请；自批被拒；交易时段未 break-glass 被拒；两名审批人通过；
5. **4:00–5:40 真实止损与回滚**：执行 rollout undo + Nginx 维护页；验证通过；再演示验证失败触发自动回滚（或并发执行只成功一次）；
6. **5:40–6:40 回放与复盘**：回放页时间轴；导出复盘 Markdown/证据包；篡改审计后校验失败定位；
7. **6:40–7:30 架构与取舍**：为什么 Redis+MySQL 双保险、为什么 RabbitMQ 不是 Kafka、为什么 K8s RBAC 是爆炸半径、砍了什么、下一步。

### 10.3 面试高频问题（提前写 1 分钟答案）

- 这和工单系统 / PagerDuty / Rundeck / Ansible / AIOps 有什么区别？
- 为什么去重要同时用 Redis 和 MySQL？Redis 挂了会怎样？DB 写成功但 Redis set 失败会怎样？
- 审计链怎么防篡改？能防内部人删库吗？为什么不用区块链？并发怎么保证不分叉？
- 四眼审批怎么防绕过？审批人怎么鉴权？审批后 Runbook 被改了怎么办？
- 交易时段冻结怎么判断？节假日/调休怎么处理？break-glass 如何防止滥用？
- K8s RBAC 给了哪些权限？为什么不允许 exec？爆炸半径怎么限制？
- 验证失败怎么回滚？回滚失败怎么办？幂等怎么保证？
- 消息队列为什么选 RabbitMQ？消息丢失/重复怎么处理？为什么不需要 Kafka？
- 你遇到的最大故障/最难的 bug 是什么？怎么定位的？（准备真实故事，如 pip 卡住/Windows SQLite 锁/WSL 端口 8080 冲突/审计 broken_at 字段）
- 如果给你更多时间/预算，下一步做什么？

## 11. 二人协作与节奏（内部参考，可不随简历公开）

- 分工：你负责买云、SSH、执行命令、截图、录屏、面试与最终判断；AI 负责架构、代码、SQL、manifests、文档、排错、验收脚本、模拟面试。
- 每天节奏：开始前发「今天目标 + 昨天阻塞」；结束前发「验收输出 + 截图/报错 + 明天第一件事」；每天至少一次 commit（哪怕只改文档）。
- 卡住规则：同一问题卡 20 分钟，就把完整报错、执行的命令、`docker compose ps/logs` 或 `kubectl get/describe` 发出来；不要同时改多个层（云、K8s、代码）导致无法定位。
- 不要做：把密码/私钥/验证码发给 AI；在实习单位电脑/网络跑本项目；使用真实数据；跳过验收进入下一阶段。
- 每周日 30 分钟复盘：本周验收是否通过？哪个任务超时？下周砍什么？必要时调整范围并更新本文件。
- 关于 ChatGPT：可以拿它做代码 review/第二意见，但让 AI 主控保持单一上下文；不要把仓库/需求拆给两边同时改。若 AI 不可用，仓库里已有 README/ROADMAP/DAY1 与测试，按验收标准也能继续。

## 12. 下一步（当前状态与待办）

1. ~~把 M1.5 更新到云主机并验收~~ **已完成（2026-12-23）**：云上 `be53fa0`，`smoke_m1.py` 10/10，公网匿名拦截/登录/登出/旧 Cookie 重放/云上浏览器与手机版均通过，记录见 [evidence/M1.5-cloud-acceptance.md](evidence/M1.5-cloud-acceptance.md)；
2. ~~归档 M1.5 证据并 push GitHub~~ **已完成**：`docs/evidence/M1.5-*` 5 个文件、`docs/evidence/ui/cloud/` 7 张截图、`M1.5-cloud-acceptance.md`；`main` 已推到 `https://github.com/2088194197-boop/dutyflow`（`cb9e9b1`）；**待用户确认：安全组删除 RDP(3389)、合并 SSH(22) 并限制来源 IP**；
3. ~~M2 代码与本地验证~~ **已完成（2026-12-23）**：`market-query-svc` + Prometheus `HighLatency` + Alertmanager webhook + 事故 `open→acknowledged→resolved` 状态机 + `alert.resolved` 处理 + RabbitMQ `dutyflow.events`/notifier + `notifications` 迁移 + `smoke_m2.py` + 测试（39 passed）+ 8 张 UI 截图；本地 `smoke_m2.py --skip-alert --skip-queue-check` 9/9；
4. ~~M2 云主机部署与验收~~ **已完成（2026-12-24）**：云上 `442ba72`；`m2_prepare.sh` → `up -d --build`（9 服务）→ `migrate.py`（001+002 applied）→ `restart nginx` → `smoke_m2.py` 12/12 `M2 SMOKE PASSED`；证据 `docs/evidence/M2-*` 9 个文件已回传，公网独立复核通过，记录见 [evidence/M2-cloud-acceptance.md](evidence/M2-cloud-acceptance.md)；
5. ~~云端浏览器人工验收与截图回传~~ **已完成（2026-12-24 10:05 CST）**：控制台 5 条事故（全部 5 / 待处置 2 / 处理中 1 / 已恢复 2）、`INC-20261224-CB249B` 闭环 + 「告警恢复」、旧事故 `#3` 走通「确认接手 → 处理中」；4 张截图存 `docs/evidence/ui/cloud-m2/` 并已补入验收记录第 3.2 节；
6. ~~M3 本地实现与验证~~ **已完成（2026-12-24）**：多角色 RBAC、Runbook DSL + 3 个预案、dry-run 计划（快照+sha256）、四眼审批（自审禁止/一人一票/30 分钟窗口/驳回/过期）、交易时段冻结 + 人工覆盖 + break-glass、`/runbooks` `/approvals` `/runbook-runs/{id}` 页面与移动端适配；`pytest` 48 passed、本地 `smoke_m3.py` 14/14、11 张 `m3-*.png` 截图审阅通过；文档 `docs/M3-RUNBOOK-APPROVAL.md`；
7. ~~M3 云主机部署与验收~~ **已完成（2026-12-25）**：云上 `931597f`（含固定演示凭据与双眼睛修复）；用户完成 9 步人工验收；助手自动重放 12 步并留存 12 张截图 `docs/evidence/ui/cloud-m3/`；审计链 entries=115、冻结覆盖已清、待审批 0；记录见 [evidence/M3-cloud-acceptance.md](evidence/M3-cloud-acceptance.md)；`M3-*` 终端证据 7 个文件（`M3-smoke.txt`、`M3-compose-ps.txt`、`M3-healthz.json`、`M3-readyz.json`、`M3-runbooks-validate.txt`、`M3-users.txt`、`M3-app-log.txt`）已回传归档；
8. ~~M4 本地实现与验证~~ **已完成（2026-12-25）**：执行器（`app/executors/`：engine/worker/k8s/nginx/nginx_reloader/httpcheck/locks）、4 个预案（新增 `close-maintenance-page`）、K8s manifests 与 RBAC、`sql/004`、`audit_chain_state` 并发审计、`http.check` 门槛/重试、失败自动回滚演练；`pytest` 129 passed（上云加固后 **141 passed**）、`smoke_m4.py`（10 步）、14 张 `m4-*.png` 审阅通过；文档 `docs/M4-EXECUTOR.md`、`docs/M4-K3S-INSTALL.md`；
9. ~~M4 云上部署与验收~~ **已完成（2026-12-28）**：云上 `109ac6b`（Compose 9 服务 + 单节点 k3s v1.37.4+k3s1 执行面）；`m4_k8s_prepare.sh` PASS=16 FAIL=0、`smoke_m4.py` 10/10 `M4 SMOKE PASSED`（run=20261228070430，真实事故 id=12 回滚成功、自动回滚 + 503 维护页、close-maintenance 恢复 200、RBAC 8 项、audit entries=203）；用户实操与助手无头 Edge 20 步公网重放（run 12/13 打开/关闭维护页，503→200）通过并留存 20 张截图 `docs/evidence/ui/cloud-m4/` + `capture-report.json`；最终审计链 entries=239、公网复核 8080 匿名 303/401、30080 200 JSON、30002/3306/6379/6443 不可达；`M4-*` 证据 11 个文件已回传；记录见 [evidence/M4-cloud-acceptance.md](evidence/M4-cloud-acceptance.md)，当天 E1–E11 见 [M4-CLOUD-INCIDENT-REVIEW.md](M4-CLOUD-INCIDENT-REVIEW.md)；`61adc18` 登录页/文案待重建 app 后上云；
10. ~~M5 本地实现与验证~~ **已完成（2026-12-29）**：回放五层时间线 + 双时区 + 播放器、复盘台账、人工复盘 5 字段与「待补充」、Markdown 8 节、证据包 7 文件 + manifest 哈希 + 导出时整链校验/篡改检测/状态行缺失、`/replay` 与回放页、迁移 005、`tests/test_m5_replay.py` 13 例、`scripts/smoke_m5.py` 10 步；`pytest` **154 passed**，本地 `smoke_m5.py` 10/10 `M5 SMOKE PASSED`，11 张 `docs/evidence/ui/m5-*.png` 审阅通过；文档 [M5-REPLAY-POSTMORTEM.md](M5-REPLAY-POSTMORTEM.md)；
11. ~~M5 云上部署与验收~~ **已完成（2026-12-29）**：云上 `a3e0865`（M4 备份 `/opt/dutyflow-backup/dutyflow-m4-20261229-1000.sql` → 同步代码 → 仅重建 `app` + 重启 `nginx` → 迁移 005）；`smoke_m5.py` 10/10 `M5 SMOKE PASSED`（事故 14；回放 90 = 59 + 31；补齐复盘；JSON `EV-20261229-EAB34A` / ZIP `EV-20261229-4DF870`；audit entries=247）；助手无头 Edge 13 步公网重放通过并留存 13 张截图 `docs/evidence/ui/cloud-m5/` + `capture-report.json`（含一次真实复盘编辑，`postmortem.updated` +1，审计 259→260、本事故 34→35；复核 entries=264、整链 valid）；公网复核 8080 匿名 303/401、30080 200 JSON `v1-good`、30002/3306/6379/6443 无应用层响应；记录见 [evidence/M5-cloud-acceptance.md](evidence/M5-cloud-acceptance.md)；`M5-*` 5 个主机证据已回传归档（2026-12-29 10:37 CST）；
12. ~~M6 演示收尾包（本地）~~ **已完成（2026-12-29）**：`scripts/{demo_seed.py,reset_demo.py,demo_reset.sh,backup_mysql.sh,restore_mysql.sh}`、`tests/test_m6_{demo_reset,demo_seed,demo_seed_e2e}.py` 23 例（全量 **177 passed**、1 warning；含内存端到端 2 例；M6 仅 SQLite + memory 覆盖，云端真实链路见第 13 条）、`docs/M6-DEMO-PLAYBOOK.md`、`docs/POSTMORTEM_SAMPLE.md`、`docs/portfolio/{ONE-PAGER,RESUME-BULLETS,INTERVIEW-QA}.md`、`.github/workflows/tests.yml`（pytest 3.11/3.12 + runbook 校验 + `bash -n` + `py_compile`）；M5 复盘 Markdown §5.3 表格 bug 修复 + 回归；README/ROADMAP 更新；
13. ~~M6 云端首跑与验收~~ **已完成（2026-12-30）**：云上 `/opt/dutyflow` 到 `2809470`（`b3afdc5` → `2809470` 经本地增量 bundle `dutyflow-m6fix.bundle` Fast-forward；M6 未改 k3s/无 rebuild/无迁移）；`bash scripts/backup_mysql.sh` 留档 `/opt/dutyflow-backup/dutyflow-m6-demo-20261230-103014.sql`（128 KB、14 表、600、SHA-256 已记录）；`bash scripts/demo_reset.sh --yes` **第四次成功**（stamp `261230022557`；A `INC-20261230-2FF4FA` + `EV-20261230-CAB596` ZIP、B `INC-20261230-34A1EE` 0/2 待审批、C `INC-20261230-8F83A6` 自动回滚 + `EV-20261230-C54768` JSON；核对 3/1/1/1、审批队列 `[1,0,0,3]`、审计链 41 条 valid、`v1-good`、入口 200、临时覆盖/静默已清）；8 个 `M6-*` 主机证据已回传（`M6-demo-reset.txt`、`M6-backup.txt`、`M6-compose.ps.txt`、`M6-k8s-workloads.txt`、`M6-healthz.json`、`M6-readyz.json`、`M6-entry.json`、`M6-app.log`（300 行、5xx=0、无 Traceback））；助手无头 Edge 16 步只读公网重放（控制台 3/1/1/1、审批队列 `[1,0,0,3]`、台账 3 行、A/B/C 事故、回放 34=21+13 步进与审计层、复盘 A 已完成/C 待补充只读、证据 42→44 整链 valid、移动端 390/390；`consoleIssues=[]`、仅预期 401）留存 `docs/evidence/ui/cloud-m6/` + `capture-report.json`；公网独立复核 8080 匿名 303/401、30080 200 `v1-good`、30002/3306/6379/6443 不可达；记录见 [evidence/M6-cloud-acceptance.md](evidence/M6-cloud-acceptance.md)；
14. **M6 收尾（下一步）**：录 5–8 分钟演示视频（先 `bash scripts/demo_reset.sh --yes` 再按 `docs/M6-DEMO-PLAYBOOK.md` 第 4 节分镜）→ 安全收尾（删 HTTP 80、SSH 22 限源，改前另开 SSH 验证；Nginx `limit_req` 可选）→ `git tag v1.0` → 简历定稿；可选：Grafana/Loki（已砍，时间富余再做）。
