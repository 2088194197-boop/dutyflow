# DutyFlow

> **面向金融值班的可执行 Runbook 与应急审计平台**
> 告警不是终点：从「告警 → 建单 → 定级 → 双人审批 → K8s/Nginx 止损 → 验证 → 证据链 → 回放复盘」，把值班处置变成可审计、可回滚、可演练的工程流程。

当前状态：已在阿里云 4C8G 主机（Rocky Linux 9）上完成 **Compose 控制面 + 单节点 k3s 执行面** 的全链路部署与验收；`pytest` **177 passed**（SQLite + 内存后端），真实告警、审批冻结、K8s/Nginx 执行、自动回滚、回放复盘与证据导出均在云端跑通。验收记录与截图归档在 [docs/evidence/](docs/evidence/)。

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

## 3. 功能总览

### 3.1 告警与建单

- 真实告警链路：`market-query-svc`（合成行情演示服务）→ Prometheus `HighLatency` 规则（`/quote` P99 > 0.8s 持续 15s）→ Alertmanager（`group_wait 5s`、`send_resolved: true`）→ Nginx → `POST /api/v1/webhooks/alertmanager`（Bearer token）自动建单；
- 告警去重：先查 MySQL `source_key`，再用 Redis `SET NX EX` 抢锁；重复告警返回 `duplicate: true`，不重复建单；并发重复返回 `409 + Retry-After`；
- 告警恢复：`resolved` webhook 更新 `alerts.status/ends_at`、写 `alert_resolved` 事件与 `alert.resolved` 审计，**不自动关闭事故**；重复恢复通知幂等；
- 事故自动建单：`INC-YYYYMMDD-<6hex>`，按 critical > warning > info 定级，记录服务、摘要、告警指纹；
- 告警按 `release` 聚合：每次发布用唯一 `release` 触发独立告警组与独立事故，便于演练与回滚验证。

### 3.2 值班处置与通知

- 状态机 `open → acknowledged → resolved`（open 可直接 resolve，并补记隐式确认）；resolved 后不可再操作；
- 页面处置面板：`确认接手` / `标记恢复`（open 直接恢复带二次确认）、可选处置备注（≤300 字）、操作者取自登录会话；
- JSON API：`POST /api/v1/incidents/{id}/acknowledge`、`POST /api/v1/incidents/{id}/resolve`；冲突 409、事故不存在 404；
- 时间线新增 `incident_acknowledged` / `incident_resolved` / `alert_resolved`；审计新增 `incident.acknowledged` / `incident.resolved` / `alert.resolved`；记录首次响应时间、恢复时间、全程用时、操作者与 IP；
- 操作者只来自登录会话（`user:<username>`），**不接受 `X-Actor` 请求头**；
- RabbitMQ topic exchange `dutyflow.events`；`incident.events`（TTL 24h）与 `notifications` 两个 durable 队列，绑定 `incident.#`；事故 `created/acknowledged/resolved` 在事务提交后 best-effort 发布（失败只记 warning，不影响业务）；
- 独立消费者 `python -m app.workers.notifier`：`event_key=event_id` 唯一键幂等落库 `notifications`，并打印「**【模拟值班群】**」通知；支持 `--once`、断线重连、未 ack 消息重投。

### 3.3 Runbook、四眼审批与交易时段冻结

- 多角色 RBAC：`值班员 requester / 审批人 approver / 管理员 admin`；数据库账号由 `scripts/seed_users.py` 维护（演示账号 `oncall / approver1 / approver2`），管理员 `opsadmin` 来自 `.env`；权限在 API 层硬校验，页面按钮只是提示；
- Runbook DSL：`runbooks/*.yaml`（前置条件、爆炸半径、步骤、验证、回滚）；动作白名单 `k8s.get_rollout`、`k8s.rollout_undo`、`nginx.enable_maintenance`、`nginx.disable_maintenance`、`http.check`，参数限定 `namespace=dutyflow`、`deployment/upstream=market-query-svc` 与固定内部 URL；加载时校验并计算 `sha256`；内置 4 个预案（只读排查 / 打开维护页 / 回滚上一版本 / 关闭维护页）；
- 处置计划（dry-run）：事故页「可执行预案」→ 生成计划（保存预案快照 + 摘要，不产生副作用）→ `/runbook-runs/{id}` 展示爆炸半径、步骤、验证、回滚、原始快照；预案文件变化后拒绝执行（`runbook_changed`）；
- 四眼审批：提交审批后需 2 名不同审批人通过（`APPROVAL_QUORUM`，默认 2）；发起人/生成人不能审批自己的计划；同一审批人只能投一票（`(run_id, approver)` 唯一）；审批与执行窗口默认 30 分钟（`APPROVAL_TTL_SECONDS`），超时惰性标记 `expired`；
- 交易时段冻结：CST 周一至周五 `09:15–11:30`、`13:00–15:00` 对破坏性预案默认冻结——冻结窗口内**提交审批必须填写 break-glass 原因**（否则 `break_glass_reason_required`）；已通过但未带 break-glass 的计划，解冻前**请求执行会被 `freeze_blocked` 拦下**；管理员可按日期覆盖为「全天冻结 / 不冻结」并写审计；break-glass 仍须 2 名审批人且全程留痕；
- 审批队列 `/approvals`：待审批 / 已通过待执行 / 已请求执行 / 驳回或过期、历史计划、变更冻结窗口与覆盖管理；导航显示待审批数量徽标；
- 计划状态 `planned → pending_approval → approved | rejected | expired`，通过后可 `execution_requested`，由执行器异步消费；
- 审计链新增 `runbook.planned`、`approval.requested`、`approval.approved`、`approval.rejected`、`runbook.execution_requested`、`runbook.expired`、`config.change_window_override`、`config.change_window_clear`；时间线新增 `runbook_*` 事件；计划/审批事件只进时间线与审计，不发 MQ。

### 3.4 执行器与自动回滚

- 异步执行：`POST /runbook-runs/{id}/execute` 只落 `execution_requested` 并写审计/事件；k3s 内 `executor`（`python -m app.executors.worker --loop`）轮询领取，状态机 `approved → executing → verifying → succeeded | rolled_back | failed`；计划页每 3 秒自动刷新进度，成功后停止轮询；
- 动作后端：K8s Deployment revision 读取与回滚（`rollout undo` 等价 patch，支持 `previous` 或指定 revision）、Nginx 维护页（ConfigMap `market-entry-conf` 的 `mode` + `maintenance.html`，reloader sidecar 每 2s 同步并 `SIGHUP`）、`http.check` 验证（状态码 + `max_duration_ms` + `attempts` + `interval_ms`）；白名单限定 `namespace=dutyflow`、`market-query-svc`；
- 执行回写：`runbook_run_steps` 记录每步 phase（step/verify/rollback）、结果、耗时、错误与 HTTP 样本；`runbook_runs` 记录 `execution_started_at/finished_at`、`execution_attempts`、`executed_by`、`verification_passed`、`execution_error`、`rollback_reason`、`rolled_back_at`；
- 失败自动回滚：验证不通过（如 `/quote` 1500ms 超过 800ms 阈值）→ 自动执行预案的 rollback 步骤（打开 Nginx 维护页）→ `rolled_back`；回滚也失败或无回滚定义 → `failed`；成功路径把未触发的回滚步骤标 `skipped`；执行器重启遗留的 `executing/verifying` 计划由 `recover_interrupted_runs` 标 `failed`（`interrupted=true`）；
- RBAC 最小权限：`deploy/k8s/10-rbac.yaml` 为 `dutyflow-executor` 仅授予命名空间 `dutyflow` 内 `pods` get/list、`apps/deployments` get/patch、`apps/replicasets` get/list、`configmaps` get/patch（仅 `market-entry-conf`）、`events` list；禁 secrets / pods-exec / delete / 跨 namespace；`m4_k8s_prepare.sh` 与 `smoke_m4.py` 含 `kubectl auth can-i` 自检；
- 并发与完整性：审批/执行请求用 `SELECT … FOR UPDATE` 行锁；执行器用 Redis 运行锁 + 条件 UPDATE + 单副本；审计链新增 `audit_chain_state` 单行状态 + 行锁，`004` 迁移回填老库；`verify` 同时核对状态行，删尾、删状态行、篡改均可发现；
- 告警链路：`market-query-svc` 的 `APP_VERSION` 作为直方图 `release` 标签（`/healthz` 返回 `version`，`DEFAULT_LATENCY_MS` 可配）；Prometheus 抓取 Compose 与 K8s 两处指标（`market-query-k8s` → `10.0.2.1:30002`），`HighLatency` 按 `release` 聚合、Alertmanager `group_by` 加 `release`；K8s 侧版本/延迟通过 `kubectl set env` 切换；
- 预案 `rollback-market-query` 验证 `/quote` 增加 800ms 耗时阈值；`close-maintenance-page` 关闭维护页并验证入口 200 与 `/quote` 恢复；
- 界面：计划详情「执行回写」面板（总览、执行/验证/回滚三阶段逐步状态、HTTP 样本、耗时与错误）、`exec-live` 执行中提示、终态卡片（执行完成 · 验证通过 / 已自动回滚止损 / 执行失败）；审批队列统计为「待审批 / 已通过待执行 / 执行队列 / 已终结」，历史计划显示执行者、耗时与回滚原因；
- 审计动作 `runbook.execution_started`、`runbook.execution_succeeded`、`runbook.execution_failed`、`runbook.rollback_started`、`runbook.execution_rolled_back`；时间线事件 `runbook_execution_started/succeeded/failed`、`runbook_rollback_started/succeeded/failed`、`runbook_execution_rolled_back`。

### 3.5 回放、复盘与证据包

- 事故回放（只读）：`GET /api/v1/incidents/{id}/replay` 与页面 `/incidents/{id}/replay` 把「事故事件 + 计划/四眼审批 + 执行步骤与验证样本 + 治理动作（冻结覆盖、复盘更新、证据导出）+ 审计哈希明细」聚合为**五层有序时间线**（事件 / 审批 / 执行 / 治理 / 审计），每项带 UTC 与 CST（UTC+8）双时间；默认「全部」= 前四层叙事（不含审计层，避免哈希明细淹没处置故事），审计层单独切换；回放只读取已落库记录，**不会重新执行任何 K8s/Nginx 动作**，且不追加审计；
- 回放播放器（纯前端、无新框架）：上一步 / 播放·暂停 / 下一步 / 显示全部、五层过滤 chip、进度计数、左右方向键切步、点击条目跳转；无 JS 时降级为完整静态时间线；页面不设自动轮询（避免打断回放），页脚随步骤更新；
- 复盘台账 `/replay`：统计（事故总数 / 待补充 / 复盘已完成 / 证据包导出）、按事故列出复盘状态（未填写 / 待补充 N 项 / 已完成）、导出次数与最近导出编号；事故页与回放页均有入口；
- 人工复盘：5 个字段（`impact_note` 影响补充、`root_cause` 根因分析、`response_review` 处置复盘、`action_items` 改进项、`owner` 复盘负责人），仅 `requester/admin` 可写（`PUT /api/v1/incidents/{id}/postmortem` 或回放页表单）；空字段显式标 `待补充`、**系统不编造**；Markdown 的摘要/影响事实/时间线/处置动作/验证与回滚证据/审计信息由已落库记录自动生成；保存写 `postmortem.updated` 审计，内容无变化不写审计；
- 复盘 Markdown：`GET /api/v1/incidents/{id}/postmortem.md`（`?download=1` 附件）输出 8 节（摘要 / 影响范围 / 时间线 / 根因分析 / 处置动作与验证 / 审计与证据 / 改进项 / 缺失项）；样例见 [docs/POSTMORTEM_SAMPLE.md](docs/POSTMORTEM_SAMPLE.md)；
- 证据包导出：`GET /api/v1/incidents/{id}/evidence?format=json|zip` 生成 **7 个文件**（`incident.json`、`timeline.json`、`runs.json`、`audit_incident.json`、`audit_chain.json`、`audit_verify.json`、`postmortem.md`）+ `manifest.json`（每个文件 SHA-256/字节数/类型、`bundle_sha256`、`manifest_sha256`、`audit_valid_at_export`、`audit_broken_at`、缺失字段）；**导出时重新校验整条审计链**并把结果写进 manifest 与导出记录；每次导出落 `evidence_exports` 行并追加 `evidence.exported` 审计；回放页与证据包面板展示最近 10 次导出记录；
- 完整性：导出的 `audit_chain.json` 含整链逐条 payload/哈希与 `audit_chain_state` 状态行；`audit_verify.json` 记录导出时点的校验结果；链被篡改后再次导出会标 `invalid` 并给出 `broken_at`；状态行缺失时 `audit_append_skipped=true` 仍可导出并明示「未能追加导出审计」。

### 3.6 审计链与安全

- 审计链：`incident.created`、`incident.acknowledged`、`incident.resolved`、`alert.resolved`、`auth.login`、`auth.logout`、`runbook.*`、`approval.*`、`config.change_window_*`、`runbook.execution_*`、`runbook.rollback_started`、`postmortem.updated`、`evidence.exported` 等动作追加 SHA-256 hash chain；`audit_chain_state` + 行锁保证并发不分叉，`GET /api/v1/audit/verify` 全链校验并定位首个异常记录；证据包导出时重新校验整链并把 `audit_valid_at_export` / `broken_at` 写入 manifest 与导出记录；回放/复盘读取不追加审计；
- 登录与会话：PBKDF2-HMAC-SHA256（600k 迭代）密码哈希；Redis 服务端会话 + `HttpOnly; SameSite=Lax` Cookie；未登录页面 303 到 `/login`、API 返回 401；登录/登出写入审计链；会话解析时再核对 `users` 表的角色与 `is_active`，停用账号/改密后旧会话失效；
- 角色权限：`requester` 可建计划、请求执行、保存复盘；`approver` 可审批（只读复盘与回放）；`admin` 可覆盖冻结窗口、创建计划、保存复盘；所有鉴权在 API 层硬校验。

### 3.7 控制台界面

- 事故值班台（统计、筛选、冻结状态、待审批横幅、审计链侧栏、服务分布、值班备忘、空状态）；
- 事故详情（处置面板、可执行预案、本事故计划、告警明细、处置时间线、审计链存证、档案字段、回放与复盘入口）；
- 处置预案库、处置计划详情（流水线、爆炸半径、四眼进度、执行回写、投票、计划审计）、审批队列、复盘台账 `/replay`、回放与复盘页（回放播放器 + 人工复盘 + 证据包导出与整链校验）、登录页、404 页；
- 15 秒快照轮询，发现变化才刷新（回放页不轮询）；移动端卡片式布局；统一「Ops Ledger」设计语言（深墨绿侧栏 + 暖石纸底 + 铜色强调 + 等宽编号/时间，无外链资源、无 CDN）；
- 安全头：`CSP self`、`X-Frame-Options: DENY`、`nosniff`、`Referrer-Policy`、`Cache-Control: no-store`；
- 界面截图归档在 `docs/evidence/ui/`（本地各阶段截图 + 公网只读重放截图），覆盖控制台、三份典型事故、回放、复盘、证据包与移动端。

### 3.8 运维与重置工具

- `scripts/m2_prepare.sh`：从 `.env` 派生 Alertmanager webhook token 文件（600）；
- `scripts/m3_prepare.sh`：迁移 + 复用/生成演示账号 + 拷回 `deploy/demo_users.txt`；`scripts/seed_users.py`：创建/重置演示角色账号（`--demo` 默认复用已有密码；`--rotate` 才轮换）；
- `scripts/m4_k3s_install.sh`：Rocky 9 上安装固定版本 k3s（`--disable traefik`、镜像加速、`--dry-run`）；`scripts/m4_k8s_prepare.sh`：构建/导入镜像、生成 Secret `dutyflow-runtime`、apply `deploy/k8s`、rollout、10 条 can-i 与连通性自检；
- `scripts/backup_mysql.sh` / `scripts/restore_mysql.sh`：MySQL 逻辑备份到 `/opt/dutyflow-backup/dutyflow-<标签>-<时间戳>.sql`（标签默认 `manual`）（校验非空、`Dump completed` 结尾、表数量与 SHA-256、600 权限）；恢复前自动备份当前库，恢复后校验 healthz/readyz；不自动清理旧备份，注意磁盘空间；
- `scripts/demo_reset.sh --yes`（可选，**仅用于测试/演示环境**）：清空 11 张业务表、把审计链归零（`GENESIS` valid）、清 Redis `dutyflow:*` 会话/锁与 RabbitMQ 队列，并调用 `scripts/demo_seed.py` 走真实业务路径重建 3 份示例事故：已恢复（回滚成功 + 复盘完整 + ZIP 导出）、待处置（1 份计划停在 0/2 待审批）、处理中（验证失败自动回滚 + 维护页 503 + 关闭维护页恢复 + 部分复盘 + JSON 导出）；`--clean-only` 只清空；`reset_demo.py` 也支持 `--dry-run`；
- `scripts/demo_seed.py` 依赖云主机本地 `docker compose`、`kubectl`、`deploy/demo_users.txt` 与 `.env`，会临时创建 Alertmanager 静默（6 分钟自动过期）并短暂注入 K8s 版本/延迟，结束时 `finally` 复位 K8s 基线、入口与冻结覆盖；造数中的告警是合成 webhook（避免依赖真实告警时序），K8s 回滚与维护页切换仍走真实执行器；
- `scripts/validate_runbooks.py` 校验预案并输出 `sha256`；`scripts/set_admin_password.py` 生成/重置管理员密码；`scripts/init_db.py` 本地建表；`scripts/migrate.py` 迁移记账（001–005）；`scripts/m2_trigger_latency.py` 注入延迟并压测 `/quote`；`scripts/send_test_alert.sh` 手工模拟告警；
- CI `.github/workflows/tests.yml`：pytest（Python 3.11 / 3.12，SQLite + memory 后端）、`scripts/validate_runbooks.py`、`bash -n scripts/*.sh`、`python -m py_compile scripts/*.py`。

### 3.9 自动化测试

- `pytest` **177 passed**（1 warning：Starlette 关于 httpx 的弃用提示，可忽略）：登录/鉴权/安全头 15、告警与建单 24、Runbook/审批/冻结 13、审计并发/执行器/回滚/引擎 89、回放/复盘/证据包 13、环境重置/造数/内存端到端 23；
- 测试环境：SQLite 临时库 + 内存去重/会话/事件总线/锁 + 测试 token；真实 MySQL/Redis/RabbitMQ/k3s 链路以云端 smoke 与验收为准；
- `scripts/smoke_m1.py`（10 步：登录、建单/去重/审计链）；`smoke_m2.py`（12 步：真实延迟注入 → 告警 → 建单 → API/表单处置 → 告警恢复 → 通知落库 → 审计）；`smoke_m3.py`（14 步：角色登录、冻结窗口、dry-run、四眼审批、break-glass、角色边界、审计链、清除覆盖、登出重放拦截；**定位为无执行器回归**）；`smoke_m4.py`（10 步真实链路：健康/匿名拦截 → 4 账号与 4 预案 → 管理员 force_open → 坏版本 + 真实告警建单 → 回滚计划/双人审批/并发执行请求 → 执行器回滚并验证成功 → 故障演练验证失败自动回滚 + 维护页 503 → 复位并关闭维护页恢复入口 200 → RBAC 自检 → 清理/登出/审计链 valid；需云上 k3s + `kubectl`）；`smoke_m5.py`（10 步：匿名拦截 → 登录 → 自动选一条含执行步骤的事故 → 回放 API 五层/排序/双时区/只读 → 回放页/台账/Markdown → approver 只读越权边界 → oncall 保存复盘/422/幂等/审计 → 导出 JSON 与 ZIP 并重算 manifest/bundle 哈希 → format/404 校验 → 登出重放拦截 + 最终整链校验；仅标准库、不触发 K8s/Nginx、可重复运行）。

## 4. 架构

### 4.1 运行架构（Compose 控制面 + k3s 执行面）

```text
值班员浏览器
  ├─ http://<IP>:8080  ─▶ Compose nginx ─▶ app:8000 (FastAPI + 控制台) ─▶ MySQL / Redis / RabbitMQ
  │                                          ▲                │
  │  Alertmanager :9093 ──webhook────────────┘                │ 提交后 best-effort 发布事件
  │      ▲                                                     ▼
  │  prometheus:9090 ◀── /metrics 5s ── market-query-svc:9102  dutyflow.events (topic)
  │      ▲                                  ▲                  ├─ incident.events (TTL 24h)
  │      │ HighLatency (P99>0.8s, for 15s)  │ /admin/latency   └─ notifications ─▶ notifier ─▶ MySQL
  │      │                                   └─ Compose 演示服务（回归用；release=compose）
  │      └── 另有 job market-query-k8s 抓取 10.0.2.1:30002 ──┐
  │                                                          │
  └─ http://<IP>:30080 ─▶ k3s NodePort ─▶ market-entry(nginx+reloader) ─▶ market-query-svc:9102
                                              │ 维护模式：503 + 维护页（ConfigMap market-entry-conf）
                                              ▼
                                        market-query-svc (k3s Deployment，APP_VERSION=v1-good；NodePort 30002 仅内网)
                                              ▲
                                        executor (k3s Deployment，SA dutyflow-executor)
                                              │ 轮询 execution_requested；经 10.0.2.1 访问 MySQL/Redis
```

- 公网只暴露 `8080`（控制台）与 `30080`（行情入口 / 维护页）；`30002`、MySQL/Redis/RabbitMQ、Prometheus/Alertmanager 一律不暴露公网；
- 云上 MySQL/Redis 由 Compose 绑定 `10.0.2.1`（`.env` 的 `DUTYFLOW_DATA_BIND=10.0.2.1`）供 k3s 内 executor 访问，安全组不放行 3306/6379；
- 登录链路：`POST /login` 先查 `users` 表（或 `.env` 内置管理员）校验 PBKDF2 密码哈希 → 生成随机会话 ID → Redis `dutyflow:session:<sid>` 存 `[username, password_fp]`（TTL 12h）→ 写 `HttpOnly; SameSite=Lax` Cookie；后续请求由中间件查 Redis，再按 `users` 表核对角色与 `is_active`（停用/改密后旧会话失效），把 `Principal` 放入 `request.state`；
- Compose 为 9 个服务：`mysql`、`redis`、`rabbitmq`、`app`、`nginx`、`notifier`、`prometheus`、`alertmanager`、`market-query-svc`；`runbooks/*.yaml` 启动时加载；业务表 13 张 + `schema_migrations` 都在 MySQL；
- k3s 执行面 `deploy/k8s/`：3 个 Deployment（`market-query-svc`、`market-entry`（nginx + reloader sidecar，NodePort 30080）、`executor`（复用 `dutyflow-app:local` 镜像，入口 `python -m app.executors.worker --loop`））；维护页开关是 ConfigMap `market-entry-conf`；`dutyflow-runtime` Secret 由 `m4_k8s_prepare.sh` 运行时从 `.env` 生成（不入 Git）；
- 回放、复盘与证据导出全部在 `app` 内同步读写 MySQL，不经 MQ、不调用执行器/K8s；
- 本地验证可用 SQLite + memory 后端（见 5.2）；云上为单节点 k3s（v1.37.4+k3s1，Rocky 9.8，4C8G）；
- 目标/后续可选项：Grafana/Loki 看板与日志聚合、真实 IM 通知、HTTPS/限流、多节点 HA、Vault 等，当前未实现（见已知限制）。

### 4.2 组件分工

| 组件 | 在系统中的职责 | 当前状态 | 后续可选 |
| --- | --- | --- | --- |
| **Nginx** | 双入口：Compose `nginx`（8080→控制台 `app:8000`，Alertmanager webhook 也经它转发）；k3s `market-entry`（NodePort 30080→行情 `market-query-svc`，维护模式返回 503 + 维护页） | 已落地：控制台入口、K8s 维护页降级（ConfigMap `market-entry-conf` + reloader sidecar） | HTTPS/限流/灰度 |
| **MySQL 8.0** | 事故、告警、时间线、审计链（含登录/登出/计划/审批/执行/复盘/导出）、通知、用户/角色、Runbook 计划与快照、审批记录、冻结覆盖、执行步骤、审计链状态、人工复盘与证据导出记录等强一致数据 | **13 张业务表** + `schema_migrations`：事故/告警/时间线/审计/通知/用户/计划/审批/冻结覆盖 + `runbook_run_steps`、`audit_chain_state` + `incident_postmortems`、`evidence_exports` | 只读副本/分区归档 |
| **Redis 7** | 多角色会话（`dutyflow:session:<sid>`）、告警去重（SET NX EX）、执行器运行锁（`dutyflow:executor:lock:<run_id>`） | 已用于去重 + 会话 + 运行锁（`LOCK_BACKEND=redis`、`DEDUPE_BACKEND=redis`、`SESSION_BACKEND=redis`） | 限流、热点缓存 |
| **RabbitMQ** | 事件总线：事故事件、通知、异步消费者；比 Kafka 更省资源，适合 4C8G | `dutyflow.events` + notifier 已接主链路；计划/审批/执行事件只进时间线与审计，未发 MQ；回放/复盘/导出为同步 DB 读/写 | 真实 IM 通知、更多事件类型 |
| **Docker / Compose** | 构建镜像、控制面/数据面/观测一键部署；执行面镜像经 `docker save → k3s ctr images import` 导入 k3s | Compose 9 服务 + k3s 3 工作负载；`DUTYFLOW_DATA_BIND` 控制 mysql/redis 绑定地址 | Compose 多机编排 |
| **Kubernetes (k3s)** | 执行面：`market-query-svc`、`market-entry`、`executor`；ServiceAccount + RBAC 限定执行器只能操作指定资源；rollout undo / 维护页真实止损 | 已接入并完成云端验收（云上单节点 k3s v1.37.4+k3s1；本地 3 节点 kubeadm 未用于验收） | 多节点、NetworkPolicy、HPA |
| **Prometheus + Alertmanager** | 采集 Compose 与 K8s 两处指标、触发/恢复 `HighLatency` 告警并回调 DutyFlow；按 `release` 分组 | 已接入；job `market-query-k8s`（`10.0.2.1:30002`）、`release` 标签聚合、`group_by` 加 `release` | Grafana 看板、更多业务规则 |
| **market-query-svc** | 合成行情演示服务：`/quote`、`/admin/latency`、`/metrics`、`/healthz`；`APP_VERSION` 作 `release` 标签、`DEFAULT_LATENCY_MS` 可配；K8s 内可切版本/延迟 | Compose（127.0.0.1:9102，回归用）+ k3s Deployment + NodePort 30002（仅内网/本机） | 被测服务，不扩展 |
| **notifier** | 独立消费者：消费 `notifications` 队列，幂等落库并打印模拟值班群消息 | 已接入；计划/执行事件暂未发 MQ | 真实钉钉/飞书/企微 |
| **Grafana / Loki** | 看板与日志聚合，辅助排障 | 未做；现有 Prometheus 指标 + 容器日志 + 审计链可支撑排障 | 可选 |
| **ConfigMap / Secret** | 配置与 Runbook 参数、交易时段、告警阈值；K8s 用 ConfigMap 控制维护页、Secret 注入运行时连接串 | `.env`、`runbooks/*.yaml`、库内冻结覆盖；`market-entry-conf`（维护页）、`dutyflow-runtime` Secret（脚本运行时生成，不入库） | Nacos / Vault |

> 没有引入额外中间件：登录由 `app/auth.py`（PBKDF2 哈希与 `next` 校验）、`app/sessions.py`（Redis/内存会话存储）与 `app/main.py` 中间件完成；Runbook 由 `app/runbooks.py`（DSL 加载与校验）、`app/services/`（users / change_window / runbook_workflow / alert_ingest / incident_actions / replay / postmortem / evidence）完成；执行器在 k3s 内运行（复用 app 镜像），`app/executors/` 负责 k8s / nginx / httpcheck / engine / worker / locks / nginx_reloader；K8s 侧 `market-query-svc` 与 Compose 侧同名演示服务并存（后者供回归）。

## 5. 快速开始

### 5.1 云主机 / 任意带 Docker 的 Linux（推荐）：1 → 5 步

前置条件：Linux（Rocky 9 / Ubuntu 22.04+），4C8G 推荐（最低 2C4G 较紧），已装 Docker 与 Compose v2；云主机安全组入方向放行 **22、8080、30080**（8080 控制台，30080 行情入口/维护页）；**不要放行 30002 / 3306 / 6379 / 5672 / 15672 / 9090 / 9093 / 9102 / 6443**。

#### 步骤 1：准备代码与配置

```bash
git clone https://github.com/2088194197-boop/dutyflow.git dutyflow
cd dutyflow
cp .env.example .env
# 编辑 .env：至少改 WEBHOOK_TOKEN、MYSQL_ROOT_PASSWORD、MYSQL_PASSWORD、RABBITMQ_PASSWORD
# 密码只用字母数字，避免 URL 转义问题；WEBHOOK_TOKEN 用 openssl rand -hex 16
# 生成管理员登录凭据（写 ADMIN_USERNAME / ADMIN_PASSWORD_HASH，提示输入密码；不写明文）
python3 scripts/set_admin_password.py --username opsadmin --write-env
bash scripts/m2_prepare.sh          # 从 .env 的 WEBHOOK_TOKEN 生成 Alertmanager token 文件（600）
```

#### 步骤 2：启动 Compose 控制面

```bash
docker compose up -d --build        # 9 个服务；首次拉取 prometheus/alertmanager 可能较慢
docker compose restart nginx        # app 重建后重新解析 upstream，避免 502
docker compose ps
curl -sS http://127.0.0.1:8080/healthz
curl -sS http://127.0.0.1:8080/readyz
```

> 拉镜像超时：不要只配阿里云 ACR 加速器（它只覆盖限定范围内的镜像，实测 `mysql:8.0` 可拉、`redis` / `nginx` / `rabbitmq` 报 `not found`）。需在 `/etc/docker/daemon.json` 的 `registry-mirrors` 追加公共回退源 `https://docker.m.daocloud.io`、`https://docker.1ms.run`，完整步骤与原因见 [docs/DAY1.md](docs/DAY1.md) 2.3。

#### 步骤 3：初始化数据库与账号，跑基础冒烟

```bash
docker compose exec app python scripts/migrate.py   # 应用 001–005 全部迁移（已应用的跳过）
bash scripts/m3_prepare.sh                          # 幂等：迁移 + 复用/生成演示账号 + 拷回 deploy/demo_users.txt
DUTYFLOW_ADMIN_PASSWORD='<你刚设置的登录密码>' python3 scripts/smoke_m1.py
python3 scripts/smoke_m2.py                         # 交互输入登录密码；约 2–4 分钟；真实延迟 → 告警 → 建单
python3 scripts/smoke_m3.py                         # 交互输入管理员密码；约 1–2 分钟；此时尚未装执行器
```

每步最后一行应打印 `… SMOKE PASSED`，退出码 0。若主机没有 `python3`，可在 app 容器内执行同一脚本（镜像已包含 `scripts/`）：`docker compose exec -e BASE_URL=http://127.0.0.1:8000 app python scripts/smoke_m1.py`（`smoke_m2.py` 需要访问宿主机 9102 触发延迟，`smoke_m3.py` 需要读取宿主机 `deploy/demo_users.txt`，建议在宿主机运行）。

演示账号 `oncall / approver1 / approver2` 的密码在 `deploy/demo_users.txt`（600 权限、已 gitignore，勿提交/外发）；首次生成后默认**固定不变**，重跑 `m3_prepare.sh` / `seed_users.py --demo` 会复用已有密码，只有显式 `--rotate` 才轮换（想自定义固定密码：把该文件改成 `用户名=密码` 三行后再跑一次 `seed_users.py --demo`）。

#### 步骤 4：安装 k3s 执行面

```bash
# 数据面改绑私网：k3s 内 executor 通过 10.0.2.1 访问 MySQL/Redis（安全组不放行 3306/6379）
grep -q '^DUTYFLOW_DATA_BIND=' .env && sed -i 's/^DUTYFLOW_DATA_BIND=.*/DUTYFLOW_DATA_BIND=10.0.2.1/' .env || echo 'DUTYFLOW_DATA_BIND=10.0.2.1' >> .env
docker compose up -d mysql redis
ss -lntp | grep -E ':(3306|6379)'    # 预期 10.0.2.1:3306 / 10.0.2.1:6379

# 阿里云安全组放行入方向 TCP 30080（0.0.0.0/0）后：
sudo bash scripts/m4_k3s_install.sh --dry-run
sudo bash scripts/m4_k3s_install.sh
sudo bash scripts/m4_k8s_prepare.sh  # 构建/导入镜像、生成 Secret、apply 清单、rollout、RBAC 与连通性自检；期望 PASS=16 FAIL=0
```

> `m4_k3s_install.sh` 会安装固定版本 k3s、写入镜像加速、`--disable traefik` 并生成 kubeconfig；`m4_k8s_prepare.sh` 会从 `.env` 生成 `dutyflow-runtime` Secret 并 `docker save → k3s ctr images import` 导入 `dutyflow-app:local`、`dutyflow-market-query-svc:local` 等镜像，需要先完成步骤 2 的 `docker compose up -d --build`。脚本与排障见 [docs/K3S-INSTALL.md](docs/K3S-INSTALL.md)。

#### 步骤 5：全链路验收

```bash
export PATH=/usr/local/bin:$PATH     # kubectl 位于 /usr/local/bin
python3 scripts/smoke_m4.py 2>&1 | tee docs/evidence/smoke-executor.txt   # 约 5–8 分钟；真实 K8s/Nginx、自动回滚、RBAC；finally 复位
python3 scripts/smoke_m5.py 2>&1 | tee docs/evidence/smoke-replay.txt     # 约 40–90 秒；回放/复盘/证据包；只写复盘与导出，可重复运行
```

- `smoke_m4.py` 会真实注入坏版本、触发真实告警、走四眼审批、并发请求执行、验证失败自动回滚并打开维护页 503、复位并用 `close-maintenance-page` 恢复入口 200；结束时 `finally` 尽量恢复基线，失败后请先手动 `kubectl apply -f deploy/k8s/30-market-query-svc.yaml` 与 `kubectl -n dutyflow patch configmap market-entry-conf --type merge -p '{"data":{"mode":"normal"}}'`；
- `smoke_m5.py` 不触发任何 K8s/Nginx 动作、无需安全组变更：自动挑选最新且含执行步骤的事故（也可 `--incident-id N` 指定），补齐这份事故的复盘、导出 JSON 与 ZIP、校验 manifest/整链并做越权与登出检查；想保留「待补充」状态可先截图再跑，或跑完后清空字段；
- **装好执行器后不要再用 `smoke_m3.py` 作验收**：常驻 executor 会在数秒内领取执行请求，`smoke_m3.py` 中「执行后仍停在 `execution_requested`」的断言会产生竞态；`smoke_m3.py` 定位为本地/无执行器回归；
- 若从旧版本升级：同步代码 → `docker compose up -d --build` → `docker compose restart nginx` → `docker compose exec app python scripts/migrate.py`（幂等）→ 需要时重跑 `sudo bash scripts/m4_k8s_prepare.sh` 与对应 smoke；旧验收证据若未入库会挡住 `git merge`，先 `mv docs/evidence/* /opt/dutyflow-backup/` 再同步；
- 每次变更前建议先备份：`bash scripts/backup_mysql.sh`（默认写入 `/opt/dutyflow-backup/`）。

**手工触发检查**：

```bash
bash scripts/send_test_alert.sh                 # 连续执行两次：第一次建单，第二次 duplicate: true
bash scripts/send_test_alert.sh
python3 scripts/m2_trigger_latency.py --seconds 45 --latency-ms 900 --concurrency 4   # 约 30–45s 后真实告警建单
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
#           MESSAGING_BACKEND=memory、LOCK_BACKEND=memory、COOKIE_SECURE=false、WEBHOOK_TOKEN=dev-webhook-token-local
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
# 回放/复盘/证据包（会写 dev.db；可指定 --incident-id）
$env:DUTYFLOW_ADMIN_PASSWORD='<管理员密码>'
.\.venv\Scripts\python.exe scripts\smoke_m5.py --base-url http://127.0.0.1:8000
```

说明：SQLite + `memory` 去重/会话/事件总线/锁只用于无 Docker 时跑通界面与状态机；**Redis 去重与会话、MySQL 建表与迁移、Nginx 入口、Prometheus/Alertmanager 真实告警链路、RabbitMQ 通知必须在 Docker Compose 环境验收**（`smoke_m2.py` 默认模式会调用真实 `m2_trigger_latency.py` 并等待真实告警）。`smoke_m3.py` 是纯状态机/HTTP 流程（不依赖真实告警），本地 SQLite 也能完整跑通 14 步；`smoke_m5.py` 只读写数据库与 HTTP，本地 SQLite 也可跑通。`smoke_m4.py` 需要云上 k3s 与 `kubectl`，本地 Windows 不运行；`pytest` 用 FakeExecutors 覆盖执行器/回滚/并发。`scripts/set_admin_password.py` 交互输入密码（不回显）；也可用 `--generate` 生成强密码。

### 5.3 自动化测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 177 passed, 1 warning（StarletteDeprecationWarning: httpx → httpx2，可忽略）
```

测试环境：SQLite 临时库 + 内存去重/会话/事件总线 + 测试 token。覆盖：建单/去重、webhook 401、resolved-only 忽略、不同告警组建两单、审计篡改检测、health/ready、登录/登出、匿名拦截与 401、`next` 站内校验、旧 Cookie 重放、登录登出审计、404 页、安全头与 CSP、静态资源缓存；值班状态机（ack/resolve/409/隐式确认/备注/actor 不可伪造/审计/事件）、告警恢复（更新告警、事件、审计、不自动关单、幂等）、通知消费幂等与坏消息处理、事件发布失败不影响业务、迁移脚本、演示服务接口与延迟注入；Runbook DSL 校验（非法动作/越界参数/必填验证与回滚/步骤 id 唯一）、冻结窗口（交易时段边界/周末/覆盖优先级）、计划生成与前置条件、四眼审批（自审禁止/重复投票/驳回/过期/break-glass）、角色 API 边界（403/409）、计划详情页与审批队列页面、审计与时间线事件、演示凭据固定性（`--demo` 复用不轮换 / 自定义文件 / `--rotate` / 短密码拒绝）；执行器与回滚（审计 20 线程并发、删尾与状态行不一致、payload 篡改；`http.check` 重试与耗时阈值、动作白名单；K8s fake 的 revision 选择/回滚 patch/越界；Nginx 维护页渲染/patch 与 reloader 同步；engine 成功 / 验证失败自动回滚 / 回滚也失败 / 无回滚 failed / 步骤失败跳过；worker 并发只成功一次、孤儿回收、请求过期；审批与执行请求并发行锁；计划页自动刷新与终态移除；审批队列统计与历史）；回放/复盘/证据（匿名拦截与 404、成功与回滚链路分层/排序/UTC-CST 双时区/验证样本/只读不追加审计、回放页无自动轮询与无 JS 降级内容、复盘台账三种状态、复盘保存权限与 422/幂等/清空/审计、Markdown 待补充→补齐、证据 JSON 7 文件哈希重算与 ZIP 8 项、manifest/bundle 哈希与导出审计、导出时篡改→`invalid+broken_at`、审计链状态行缺失→`audit_append_skipped`、format 校验与 401/404）；环境重置/造数（重置 dry-run/确认/清表/状态行/Redis 失败容错、造数参数/静默/超时/预检/终态/复位、FakeWorld+FakeKubectl 全链路内存端到端）。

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
| GET | `/api/v1/runbook-runs?limit=50`、`/api/v1/runbook-runs/{id}` | 处置计划列表 / 详情（含当前用户 `can`、审批记录、时间线、审计、快照、`steps` 执行步骤回写、`step_counts`、`verification_passed`、`execution_error`、`rollback_reason` 等执行字段）；**需登录** |
| POST | `/api/v1/runbook-runs/{id}/request-approval`、`/approve`、`/reject`、`/execute` | 计划状态流转：提交四眼审批 / 审批通过 / 驳回 / 请求执行；自审 403、重复投票 409、冻结 409、过期 409；可选 JSON body `{"note": "..."}`；**`/execute` 只把计划落为 `execution_requested`（200），由 k3s 执行器异步领取，两个并发请求只有一个成功**；**需登录** |
| GET | `/api/v1/incidents/{id}/replay` | 事故回放（只读）：五层时间线（事件/审批/执行/治理/审计）、UTC+CST 双时区、runs 快照、审计整链校验状态、复盘与最近导出；**需登录**；不追加审计、不触发执行器 |
| GET | `/api/v1/incidents/{id}/postmortem.md` | 复盘 Markdown（8 节；缺失人工字段标「待补充」）；`?download=1` 以附件下载；**需登录** |
| PUT | `/api/v1/incidents/{id}/postmortem` | 保存人工复盘：5 字段（`impact_note`/`root_cause`/`response_review`/`action_items` ≤4000 字、`owner` ≤64）；仅 requester/admin（其他角色 403）；未知字段/超长 422；写 `postmortem.updated` 审计，内容无变化不写审计；**需登录** |
| GET | `/api/v1/incidents/{id}/evidence?format=json\|zip` | 证据包导出：7 文件 + manifest（每文件 SHA-256、`bundle_sha256`、`manifest_sha256`、`audit_valid_at_export`、`broken_at`）；**导出时重新校验整条审计链**、落 `evidence_exports` 并追加 `evidence.exported` 审计；`format` 仅 `json`/`zip`（否则 422）、`?download=1` 附件；**需登录**；GET 带副作用且非幂等（每次导出新增记录与审计） |
| GET | `/api/v1/config/change-window` | 当前冻结状态、下一次切换、未来 14 天人工覆盖；**需登录** |
| PUT / DELETE | `/api/v1/config/change-window/override` | 管理员设置/清除某日冻结覆盖（`effective_date` 缺省=今天 CST、`mode=force_frozen/force_open`、`note`）；非管理员 403；**需登录** |
| POST | `/login` | 控制台登录（表单 `username`、`password`、`next`）；账号来自 `users` 表或 `.env` 管理员；成功 303 + `Set-Cookie: dutyflow_session`，失败 401；公开 |
| GET | `/logout` | 注销：删除 Redis 会话 + 写 `auth.logout` 审计 + 清 Cookie；303 回 `/login` |
| GET | `/healthz` | 存活检查；公开 |
| GET | `/readyz` | 就绪检查：`database`、`dedupe`、`dedupe_backend`；异常返回 503；公开 |
| POST | `/incidents/{id}/acknowledge`、`/incidents/{id}/resolve` | 控制台表单入口（`note` 表单字段；需值班员/管理员）；成功 303 回详情并带 `?notice=acked` 或 `resolved`，冲突带 `?notice=already_acknowledged` 或 `already_resolved`；未登录 303 到登录页 |
| GET | `/`、`/incidents/{id}` | 值班控制台与事故详情页（含可执行预案、本事故计划、回放与复盘入口）；未登录 303 到 `/login?next=...` |
| GET | `/runbooks`、`/runbook-runs/{id}`、`/approvals` | 处置预案库、处置计划详情、审批队列（含变更冻结窗口与管理员覆盖）；未登录 303 到登录页 |
| GET | `/replay`、`/incidents/{id}/replay` | 复盘台账（事故复盘状态/导出次数/审计链校验）与回放+复盘+证据包页面（播放器、人工复盘表单、导出与校验面板）；未登录 303 到登录页；回放页不自动轮询 |
| POST | `/incidents/{id}/runbooks/{name}/plan`、`/runbook-runs/{id}/request-approval`、`/approve`、`/reject`、`/execute` | 控制台表单入口，成功 303 回计划页并带 `?notice=...`；错误码回显（如 `freeze_blocked`、`self_approval_forbidden`、`duplicate_approval`） |
| POST | `/runbooks/change-window/override`、`/runbooks/change-window/clear` | 管理员表单：设置/清除当日冻结覆盖；非管理员 303 回审批队列带 `?notice=forbidden_role` |
| POST | `/incidents/{id}/postmortem` | 表单保存人工复盘（字段同上）；成功 303 回 `/incidents/{id}/replay?notice=postmortem_saved#postmortem`；无权限 303 `forbidden_role`；校验失败 303 `postmortem_invalid` |
| GET | `/docs`、`/redoc`、`/openapi.json` | FastAPI 文档（公开；业务 API 本身仍受登录保护） |

内部端口（仅 `127.0.0.1`）：`market-query-svc` `:9102`（`/quote`、`/admin/latency`、`/metrics`、`/healthz`）、Prometheus `:9090`、Alertmanager `:9093`。K8s 执行面（k3s，NodePort）：`market-entry`（入口/维护页）`30080` 对公网开放，`market-query-svc` `30002` 仅内网；云上 MySQL/Redis 由 Compose 改绑 `10.0.2.1`（VPC 私网、安全组不放行）。

## 7. 数据模型

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `incidents` | `incident_no`、`title`、`severity`、`status`、`service`、`source_key`、`acknowledged_at`、`resolved_at`、时间戳 | 一次事故；`incident_no` 与 `source_key` 唯一；`status` 为 `open/acknowledged/resolved` |
| `alerts` | `incident_id`、`fingerprint`、`alertname`、`severity`、`status`、`labels_json`、`annotations_json`、`starts_at`、`ends_at` | 事故下的告警明细；`(incident_id, fingerprint)` 唯一；告警恢复时 `status=resolved`、写 `ends_at` |
| `incident_events` | `incident_id`、`event_type`、`actor`、`message`、`payload_json` | 时间线事件：`incident_created`、`alert_received`、`incident_acknowledged`、`incident_resolved`、`alert_resolved`，以及 `runbook_planned`、`runbook_approval_requested`、`runbook_approval_recorded`、`runbook_approved`、`runbook_rejected`、`runbook_execution_requested`、`runbook_expired`、`runbook_execution_started`、`runbook_execution_succeeded`、`runbook_execution_failed`、`runbook_rollback_started`、`runbook_rollback_succeeded`、`runbook_rollback_failed`、`runbook_execution_rolled_back` |
| `audit_logs` | `incident_id`、`action`、`actor`、`payload_json`、`prev_hash`、`entry_hash`、`created_at` | 全局 hash chain；`entry_hash` 唯一；`incident_id` 可为 NULL（登录/登出/冻结覆盖） |
| `notifications` | `event_key`（唯一）、`event_type`、`incident_id`、`incident_no`、`channel`、`message`、`payload_json`、`created_at` | 通知消费者落库；`event_key=event_id` 幂等；`incident_id` FK `ON DELETE SET NULL` |
| `users` | `username`（唯一）、`role`、`display_name`、`password_hash`、`is_active`、时间戳 | 业务账号：`requester / approver / admin`；`opsadmin` 环境管理员不写此表；登录/会话解析按 `users` 校验角色与启用状态 |
| `runbook_runs` | `run_no`（唯一）、`incident_id`、`runbook_name/title/version`、`risk`、`destructive`、`break_glass`、`break_glass_reason`、`status`、`snapshot_json`、`snapshot_sha256`、`plan_json`、`created_by/requested_by/approved_at/...`、`approval_expires_at`、`execution_expires_at`、`rejected_by/at/reason`、`execution_requested_by/at/note`、`expired_at`、`execution_started_at`、`execution_finished_at`、`execution_attempts`、`executed_by`、`execution_error`、`verification_passed`、`rollback_reason`、`rolled_back_at` | 处置计划：dry-run 快照 + 审批/执行状态 + 执行器回写；`incident_id` FK CASCADE |
| `runbook_approvals` | `run_id`、`approver`、`decision`、`note`、`created_at` | 审批投票；`UNIQUE(run_id, approver)` 保证一人一票；FK CASCADE |
| `freeze_overrides` | `effective_date`（PK，CST 日期）、`mode`、`note`、`updated_by`、`updated_at` | 人工冻结覆盖：`force_frozen` / `force_open`；优先于自动交易时段规则 |
| `runbook_run_steps` | `run_id`、`seq`、`phase`（`step`/`verify`/`rollback`）、`step_id`、`title`、`action`、`target`、`params_json`、`status`、`duration_ms`、`result_json`、`error`、`started_at`、`finished_at` | 执行步骤回写：每步成功/失败/跳过、耗时、HTTP 样本与 revision；`UNIQUE(run_id, phase, step_id)`；FK CASCADE |
| `audit_chain_state` | `id`（固定 1）、`last_hash`、`last_id`、`entries`、`updated_at` | 链头状态行：`append_audit` 以 `SELECT ... FOR UPDATE` 锁该行串行追加；`verify` 末尾核对 entries/last_hash，被整行删除或截断可发现 |
| `incident_postmortems` | `incident_id`（唯一，FK CASCADE）、`impact_note`、`root_cause`、`response_review`、`action_items`、`owner`、`created_by/at`、`updated_by/at` | 人工复盘：一事故一条；空串视为未填（「待补充」）；保存写 `postmortem.updated` 审计 |
| `evidence_exports` | `export_no`（唯一 `EV-YYYYMMDD-<6hex>`）、`incident_id`（FK CASCADE）、`incident_no`、`generated_by/at`、`format`、`file_count`、`bundle_bytes`、`bundle_sha256`、`manifest_sha256`、`manifest_json`、`audit_valid`、`audit_entries`、`audit_broken_at`、`audit_checked_at`、`audit_append_skipped`、`missing_fields_json` | 证据导出记录：只增不改；`manifest_json` 为规范化 JSON 原文，供离线重算哈希；回放页展示最近 10 条 |
| `schema_migrations` | `version`、`applied_at` | `scripts/migrate.py` 维护的迁移记账表（001–005） |

DDL 见 [sql/001_init.sql](sql/001_init.sql)、[sql/002_m2_notifications.sql](sql/002_m2_notifications.sql)、[sql/003_m3_runbooks.sql](sql/003_m3_runbooks.sql)、[sql/004_m4_executor.sql](sql/004_m4_executor.sql)、[sql/005_m5_postmortem.sql](sql/005_m5_postmortem.sql)；ORM 模型见 [app/models.py](app/models.py)。

## 8. 审计链

- 创世哈希：`0` × 64；
- 每条记录：`entry_hash = SHA256(prev_hash | action | actor | incident_id | canonical_json(payload) | created_at)`；
- `canonical_json` 使用 `sort_keys=True`、无多余空格、保留中文；
- `GET /api/v1/audit/verify` 从头复算，返回首个不一致记录的 `broken_at`；
- 动作：`incident.created`、`incident.acknowledged`、`incident.resolved`、`alert.resolved`、`auth.login`、`auth.logout`、`runbook.planned`、`approval.requested`、`approval.approved`、`approval.rejected`、`runbook.execution_requested`、`runbook.expired`、`config.change_window_override`、`config.change_window_clear`、`runbook.execution_started`、`runbook.execution_succeeded`、`runbook.execution_failed`、`runbook.rollback_started`、`runbook.execution_rolled_back`、`postmortem.updated`（更新复盘，payload 记变更字段与缺失项）、`evidence.exported`（导出证据包，payload 记 export_no、文件数/字节、bundle/manifest 哈希、导出时审计校验结果）；
- 计划/审批的动作记录 `incident_id` 关联到事故；审批快照（`snapshot_json` + `snapshot_sha256`）落在 `runbook_runs`，用于发现「审批后预案被改」；
- **导出时校验与留痕**：`/evidence` 在生成证据包前重新执行整链校验，把 `audit_valid_at_export`、`audit_broken_at`、校验时 entries/链尾写入 manifest 与 `evidence_exports` 行，随后追加 `evidence.exported` 审计；因此同一份证据包可自证「导出时链是否完整」；链被篡改时仍允许导出（便于取证），但 manifest/页面/导出记录会明确标 `invalid` 并给出 `broken_at`；若链状态行缺失导致无法追加导出审计，导出仍落库并标 `audit_append_skipped=true`；回放、复盘 Markdown、台账与证据读取均为只读，不追加审计；
- 状态流转的「更新事故/告警/计划 + 时间线 + 审计」在同一 DB 事务；MQ 事件在 commit 之后发布（计划/审批不发布 MQ）；
- **并发安全**：`append_audit` 先 `SELECT ... FOR UPDATE` 锁 `audit_chain_state` 单行（id=1）再取 `last_hash`/`last_id` 并递增 `entries`，同一事务内完成；MySQL 由行锁串行化，SQLite 由 `BEGIN IMMEDIATE` 串行化；20 并发压测只产生一条不分叉的链；
- **防截断/防洗白**：`verify_audit_chain` 末尾核对 `audit_chain_state.entries` 与 `last_hash` 是否与记录一致；若状态行被整行删除但仍有审计记录，`append_audit` 抛 `AuditChainIntegrityError`（拒绝重建链头），`verify` 返回 `valid=false` 并提示状态行缺失；`004` 对历史库回填状态行；
- 仍属「篡改可发现」而非防删库：拥有 DB 超级权限者可同时改记录与状态行，演示/生产应限制 DB 账号与备份。

## 9. 安全与合规

- 本仓库只使用**合成/演示数据**，不接入真实交易、不接入实习单位网络，不使用实习单位任何数据或截图；`market-query-svc` 行情为随机合成；
- `.env` 已被 `.gitignore` 忽略；公网部署前必须修改默认密码与 `WEBHOOK_TOKEN`；Alertmanager token 文件 `deploy/alertmanager/webhook_token` 由脚本派生、600 权限、已 gitignore；
- 多角色登录：PBKDF2-HMAC-SHA256（600,000 迭代）密码哈希、Redis 服务端会话、`HttpOnly; SameSite=Lax` Cookie、登录/登出写审计链；会话解析时按 `users` 表核对角色与 `is_active`；明文密码不入库、不进 Git；
- 演示/业务账号：明文只写入 `deploy/demo_users.txt`（600 权限、已 gitignore；`--demo` / `m3_prepare.sh` 默认复用固定密码、不轮换，`--rotate` 才轮换；公网演示的固定密码请自行换成不易猜的值，不要复用云主机/仓库/管理员密码）；管理员 `opsadmin` 的密码哈希只放 `.env`；生产/公开演示前应改掉演示账号或删除该文件；
- 操作者身份只取自登录会话；`X-Actor` 请求头被忽略（`smoke_m2.py` 含伪造头测试）；
- 当前公网为 `http://<IP>:8080`，`COOKIE_SECURE=false`；上 HTTPS 后改为 `true`；登录失败尚无速率限制/锁定，长期公网开放前建议在 Nginx 加 `limit_req` 或接入 WAF；
- 网络暴露：公网只开 **8080**（控制台/健康检查）与 **30080**（K8s `market-entry` 入口与维护页）；MySQL/Redis/RabbitMQ/Prometheus/Alertmanager/Compose 版 `market-query-svc` 只绑本机回环；云上 MySQL/Redis 通过 `DUTYFLOW_DATA_BIND=10.0.2.1` 仅绑 VPC 私网供 k3s 执行器访问，**安全组不放行 30002/3306/6379/6443/15672/9090/9093**；Prometheus/Alertmanager 无鉴权，严禁暴露公网；
- K8s 最小权限：`deploy/k8s/10-rbac.yaml` 只给 `dutyflow` 命名空间内的执行器 ServiceAccount 最小 Role（pods get/list；deployments get/patch；replicasets get/list；仅 `market-entry-conf` 的 configmaps get/patch；events list；无 secrets/exec/delete/跨命名空间）；`market-entry` 只读该 ConfigMap；运行期 Secret `dutyflow-runtime` 由 `m4_k8s_prepare.sh` 从 `.env` 生成、不入 Git；维护页内容会公开展示在 30080，文案不要写敏感信息；
- 回放/复盘/导出：回放与复盘 Markdown 只读取已落库的记录，**不会重新执行任何 K8s/Nginx 动作**，也不新增事故事件；复盘写权限仅 `requester/admin`（approver 只读，API 403、表单 303 回只读提示）；证据包含审计 payload、告警载荷、处置备注与人工复盘等敏感材料，导出文件按敏感材料管理（公网演示环境只放合成数据）；`GET /evidence` 有副作用且非幂等（每次导出新增导出记录与 `evidence.exported` 审计），页面导出按钮带二次确认；导出无对象存储、无自动清理，展示最近 10 条；
- **CSRF token、登录限速/锁定、账号停用 UI 仍未实现**，公开演示时建议限制来源或加 Nginx 限流；
- 审计链仅用于篡改可发现，不防内部人删库；演示环境不要使用真实敏感数据；
- 安全组收紧（关闭未使用的 22/HTTP 80 或限源、只留 8080/30080）需按云厂商控制台人工执行；修改 SSH 规则前先另开一个 SSH 会话验证，避免把自己锁在外面。

## 10. 目录结构

```text
dutyflow/
├── app/                      # FastAPI 应用
│   ├── api/                  # health / webhooks / incidents / audit / notifications / runbooks / config / replay 路由
│   ├── services/             # alert_ingest、incident_actions、users、change_window、runbook_workflow、replay、postmortem、evidence
│   ├── executors/            # engine（状态机/验证/自动回滚）、worker、k8s、nginx、nginx_reloader、httpcheck、locks
│   ├── workers/notifier.py   # RabbitMQ 通知消费者（幂等落库 + 模拟值班群）
│   ├── static/               # app.css / app.js / favicon.svg（无外链资源）
│   ├── runbooks.py           # Runbook DSL 模型、加载、校验与动作白名单
│   ├── auth.py               # PBKDF2 密码哈希、密码策略、next 站内校验
│   ├── sessions.py           # Redis / 内存服务端会话
│   ├── messaging.py          # 事件发布与 RabbitMQ 拓扑（Memory/RabbitMQ）
│   ├── webmeta.py            # 操作者/IP/UA 提取、require_role（不信任 X-Actor）
│   ├── audit.py              # 审计 hash chain
│   ├── dedupe.py             # Redis / 内存去重
│   ├── models.py / schemas.py / config.py / db.py / timeutil.py（UTC/CST 双时区）
│   └── main.py               # 登录/登出、多角色鉴权中间件、控制台/计划/审批/回放与复盘页面与表单路由
├── templates/                # Jinja2 页面（login / console_base / index / incident / runbooks / runbook_run / approvals / replay / replay_index / error）
├── runbooks/                 # 4 个预案：inspect-market-query / open-maintenance-page / close-maintenance-page / rollback-market-query
├── demo/market-query-svc/    # 合成行情演示服务（/quote /admin/latency /metrics）
├── deploy/
│   ├── nginx/dutyflow.conf
│   ├── prometheus/{prometheus.yml,alerts.yml}
│   ├── alertmanager/{alertmanager.yml,README.md}
│   └── k8s/                  # 00-namespace / 10-rbac / 20-market-entry / 30-market-query-svc / 40-executor
├── sql/                      # 001_init.sql / 002_m2_notifications.sql / 003_m3_runbooks.sql / 004_m4_executor.sql / 005_m5_postmortem.sql
├── scripts/                  # smoke_m1..m5.py / migrate.py / m2_prepare.sh / m3_prepare.sh / m4_k3s_install.sh / m4_k8s_prepare.sh / m2_trigger_latency.py / set_admin_password.py / seed_users.py / validate_runbooks.py / send_test_alert.sh / init_db.py / demo_reset.sh / demo_seed.py / reset_demo.py / backup_mysql.sh / restore_mysql.sh
├── tests/                    # pytest 测试（177 例）
├── .github/workflows/        # CI：pytest（Python 3.11/3.12，SQLite + memory 后端）+ runbook 校验 + bash -n + py_compile
├── docs/                     # DAY1 / QA-DAY1 / AUTH-UI / ALERT-ACTION / RUNBOOK-APPROVAL / EXECUTOR / K3S-INSTALL / CLOUD-INCIDENT-REVIEW / REPLAY-POSTMORTEM / POSTMORTEM_SAMPLE / TECH-STACK / evidence/
├── docker-compose.yml        # Compose 控制面：9 服务（app/nginx/notifier/数据面/Prometheus/Alertmanager/演示服务）
├── Dockerfile
└── requirements*.txt
```

## 11. 文档与证据

**技术文档**（`docs/`）：

- [docs/DAY1.md](docs/DAY1.md)：云主机采购、首日启动、验收、排障与回传记录；
- [docs/QA-DAY1.md](docs/QA-DAY1.md)：首日复盘问答——真实踩过的坑与处理（采购、安全组、镜像源、GitHub、Nginx 502、登录/界面返工、本地验证）；
- [docs/AUTH-UI.md](docs/AUTH-UI.md)：单用户/多角色登录、鉴权设计、界面重做、本地验收记录、云主机更新与回滚；
- [docs/ALERT-ACTION.md](docs/ALERT-ACTION.md)：真实告警链路、演示服务与规则、状态机、事件总线与通知幂等、迁移、配置、本地验证、云主机部署验收、排障与回滚；
- [docs/RUNBOOK-APPROVAL.md](docs/RUNBOOK-APPROVAL.md)：多角色 RBAC、Runbook DSL 与动作白名单、处置计划状态机、四眼审批、交易时段冻结与 break-glass、数据模型、页面、本地验证、云主机部署验收、排障与已知限制；
- [docs/EXECUTOR.md](docs/EXECUTOR.md)：执行器——混合部署架构、DSL 扩展、异步执行状态机、动作后端与 RBAC、验证失败自动回滚、release 告警、并发与审计链完整性、数据模型、本地验证、云端部署验收与回滚；
- [docs/K3S-INSTALL.md](docs/K3S-INSTALL.md)：云上单节点 k3s 安装、安全组、镜像导入、`m4_k8s_prepare.sh`、排障与卸载；
- [docs/CLOUD-INCIDENT-REVIEW.md](docs/CLOUD-INCIDENT-REVIEW.md)：上云故障复盘（E1–E11：现象 / 根因 / 修复 / 验证 / 教训）与「如果重来一次」检查清单；
- [docs/REPLAY-POSTMORTEM.md](docs/REPLAY-POSTMORTEM.md)：事故回放、人工复盘与证据包——回放五层与双时区、复盘字段与「待补充」、Markdown 8 节、7 文件证据包与 manifest 哈希、导出时整链校验与篡改/状态行缺失处理、页面/播放器/API、迁移、本地验证、云端部署验收与回滚、排障与已知限制；
- [docs/POSTMORTEM_SAMPLE.md](docs/POSTMORTEM_SAMPLE.md)：真实导出的事故复盘 Markdown 样例；
- [docs/TECH-STACK.md](docs/TECH-STACK.md)：技术栈全景——框架/库/平台/自研四层、9 个容器逐层讲清、登录/告警/Runbook 三条链路串讲、学习顺序；
- [docs/evidence/](docs/evidence/)：验收记录、`smoke_*.py` 输出、主机采集日志，以及 `docs/evidence/ui/` 下的界面与公网重放截图（含桌面与移动端）。**历史证据按当时文件名归档，未随本次文档改名**（如 `M4-cloud-acceptance.md`、`cloud-m4/` 等）。

**云端验收摘要**：2026-12-23 至 12-30 在阿里云 4C8G 主机（Rocky 9.8，华南 1 深圳）完成：控制台/回放 `http://<IP>:8080`、行情入口 `http://<IP>:30080`；公网匿名访问控制台 303 → `/login`、业务 API 401；`smoke_m1`–`smoke_m5` 全部通过（真实告警、四眼审批与冻结、真实 K8s 回滚与验证失败自动回滚 + Nginx 维护页 503、回放/复盘/证据包、RBAC 自检）；公网探测 30002 / 3306 / 6379 / 6443 无应用层响应；每次变更前均已做 MySQL 逻辑备份（`/opt/dutyflow-backup/`）。

## 12. 已知限制

- **架构与可用性**：k3s 单节点、执行器单副本（Deployment `Recreate`，靠 Redis 运行锁 + DB 条件 UPDATE 防重复执行；执行器崩溃时 `execution_requested` 计划会被下一个 worker 领取，`executing/verifying` 计划由 `recover_interrupted_runs` 标为失败并写审计）；控制面仍是 Compose 单机，不是 HA；事件发布为 commit 后 best-effort，无 outbox；通知消费者单实例、无死信队列；Prometheus/Alertmanager 单实例；
- **执行器范围**：动作白名单只有 4 类（K8s `get_rollout`/`rollout_undo` 仅 `dutyflow/market-query-svc`；Nginx 维护页开关仅 `market-entry-conf`；`http.check` 仅内部地址）；`rollout_undo` 只支持 `to_revision=previous`；验证器只有 `http.check`（状态码 + 耗时阈值 + 重试），无业务指标/日志断言；执行器指标未接 Prometheus；维护页经 reloader 每 2s 轮询 ConfigMap 生效；未做 NetworkPolicy；`deploy/k8s/30-market-query-svc.yaml` 以 `APP_VERSION`/`DEFAULT_LATENCY_MS` 切换版本来模拟发布，非真实镜像升级；执行器与计划/审批事件不发 MQ；
- **审批与冻结**：交易时段固定为 CST 周一至周五 09:15–11:30、13:00–15:00，无法定节假日/临时休市；审批/执行过期为惰性判定；break-glass 为单人事先声明 + 双人审批，无事后复核流；Runbook YAML 启动时加载缓存，改文件需重启 app；账号由 CLI 维护；
- **回放 / 复盘 / 证据包**：回放是「已落库记录的重放」，不重放 MQ 消息、不保存执行时点页面截图、不重新执行动作；治理层（冻结覆盖/复盘/导出）按事故时间窗（建档→恢复或当前）与 `incident_id` 关联归属，跨事故的登录/登出不在事故时间线中（审计层只含 `incident_id` 命中的审计行）；回放/复盘/导出均同步读 MySQL，不做缓存或预计算；复盘不强制全填（缺失显示「待补充」），无审批/会签流程；导出记录页面只展示最近 10 条，无对象存储、无保留策略/清理任务；`GET /evidence` 有副作用且非幂等；证据包不含截图/附件，时间只提供 UTC 与 CST（UTC+8）；回放列表/台账一次最多取最近 60 条事故、400 条导出；
- **告警与通知**：Prometheus 仅 `HighLatency` 一条真实规则，TSDB 保留 3 天；二者无鉴权、仅绑定 `127.0.0.1`；通知为「模拟值班群」（只落库 + 容器日志），不接真实钉钉/飞书/企业微信；无升级/值班表；告警恢复不自动关单（有意设计），事故 resolved 后不可重开，无「误报/忽略」分支；
- **安全**：无 CSRF token、无登录失败限速/锁定、无账号停用 UI；`/docs` 公开；当前为 `http://<IP>:8080` 明文，无域名/HTTPS（`COOKIE_SECURE=false`，上 HTTPS 后改 `true`）；未引入 Vault；审计链只用于篡改可发现，不防内部人删库；安全组仍待收紧（关闭未使用的 HTTP 80、SSH 22 限源或收窄来源）；
- **观测**：未做 Grafana/Loki 看板与日志聚合；依赖 Prometheus 指标 + 容器日志 + 审计链排障；
- **环境重置与备份**：`scripts/demo_reset.sh --yes` / `reset_demo.py` 会不可逆清空 11 张业务表、把审计链状态行重置为 `GENESIS`、清 Redis `dutyflow:*` 键（所有会话失效）/RabbitMQ 两个队列/演示延迟，**只用于测试/演示环境，绝不能在真实生产数据上运行**；造数脚本依赖云上 `docker compose`、`kubectl`、`deploy/demo_users.txt` 与 `.env`；备份为逻辑备份（`mysqldump --single-transaction`），无定时备份/异地容灾，恢复需人工演练；CI 只覆盖 SQLite + memory 后端的 pytest 与脚本静态检查，MySQL/Redis/RabbitMQ/k3s 真实链路以云端 smoke 与验收为准；
- **部署环境**：已在阿里云 4C8G 主机（Rocky 9.8，Docker 29.10 + Compose v5.8，单节点 k3s v1.37.4+k3s1）完成端到端验收；本地 3 节点 kubeadm 集群未用于验收，仅保留为练习。
