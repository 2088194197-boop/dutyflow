# DutyFlow

> **面向金融值班的可执行 Runbook 与应急审计平台**
> 告警不是终点：从「告警 → 建单 → 定级 → 双人审批 → K8s/Nginx 止损 → 验证 → 证据链 → 回放复盘」，把值班处置变成可审计、可回滚、可演练的工程流程。

当前状态（2026-12-30）：**M1「告警 → 事故 → 去重 → 审计链」、M1.5「单用户登录 + 界面重做」、M2「真实 Prometheus/Alertmanager 告警 + 值班状态机（ack/resolve）+ RabbitMQ 通知」、M3「Runbook DSL + 多角色 RBAC + 四眼审批 + 交易时段冻结 + dry-run 处置计划」、M4「k3s 执行器 + K8s 回滚/Nginx 维护页 + 验证与失败自动回滚 + RBAC + 审计并发安全」、M5「事故回放 + 人工复盘 + 证据包导出」与 M6「演示基线与收尾包」均已在阿里云主机完成验收**（M4 云验收见 [docs/evidence/M4-cloud-acceptance.md](docs/evidence/M4-cloud-acceptance.md)，当天上云故障复盘见 [docs/M4-CLOUD-INCIDENT-REVIEW.md](docs/M4-CLOUD-INCIDENT-REVIEW.md)，M5 云验收见 [docs/evidence/M5-cloud-acceptance.md](docs/evidence/M5-cloud-acceptance.md)，M6 云验收见 [docs/evidence/M6-cloud-acceptance.md](docs/evidence/M6-cloud-acceptance.md)，其余见 [M1.5](docs/evidence/M1.5-cloud-acceptance.md)、[M2](docs/evidence/M2-cloud-acceptance.md)、[M3](docs/evidence/M3-cloud-acceptance.md)；步骤见 [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md)、[docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md)、[docs/M3-RUNBOOK-APPROVAL.md](docs/M3-RUNBOOK-APPROVAL.md)、[docs/M4-EXECUTOR.md](docs/M4-EXECUTOR.md)、[docs/M4-K3S-INSTALL.md](docs/M4-K3S-INSTALL.md)、[docs/M5-REPLAY-POSTMORTEM.md](docs/M5-REPLAY-POSTMORTEM.md)）。云上 `main` 为 **M5 验收版本 `a3e0865`**（M3 `931597f` → M4 `109ac6b` → M5 `a3e0865`；`61adc18` 的登录页/文案已随 M5 上云）；M5 云验收：`smoke_m5.py` 10/10 `M5 SMOKE PASSED`（事故 14；回放 90=59+31；JSON `EV-20261229-EAB34A` / ZIP `EV-20261229-4DF870`；audit entries=247）、13 张公网重放截图 `docs/evidence/ui/cloud-m5/`（含一次真实复盘编辑 +1 审计，复核 entries=264、整链 valid）、公网复核 30002/3306/6379/6443 无应用层响应，见 [docs/evidence/M5-cloud-acceptance.md](docs/evidence/M5-cloud-acceptance.md)；M5 本地 154 passed、11 张 `m5-*.png`（见 [docs/M5-REPLAY-POSTMORTEM.md](docs/M5-REPLAY-POSTMORTEM.md)）。**M6 演示收尾包已完成云端验收（2026-12-30；云上 `2809470`）**：云上 `demo_reset.sh --yes` 第四次成功（A `INC-20261230-2FF4FA` / B `INC-20261230-34A1EE` 0/2 待审批 / C `INC-20261230-8F83A6` 自动回滚 + 恢复；审计链 41 条 valid、入口 `v1-good`），8 个 `M6-*` 主机证据与 16 张只读公网重放截图 `docs/evidence/ui/cloud-m6/` 已归档；本地验证 177 passed；一键重置/造数 `scripts/reset_demo.py` + `scripts/demo_seed.py` + `scripts/demo_reset.sh`、MySQL 备份/恢复 `scripts/backup_mysql.sh` / `scripts/restore_mysql.sh`、5–8 分钟演示分镜、作品包三件套（[一页纸](docs/portfolio/ONE-PAGER.md) / [简历 bullet](docs/portfolio/RESUME-BULLETS.md) / [面试问答](docs/portfolio/INTERVIEW-QA.md)）与 GitHub Actions CI；见 [docs/M6-DEMO-PLAYBOOK.md](docs/M6-DEMO-PLAYBOOK.md) 与 [docs/POSTMORTEM_SAMPLE.md](docs/POSTMORTEM_SAMPLE.md)。**下一步：5–8 分钟演示视频、安全组收紧、`git tag v1.0`、简历定稿**；完整目标架构、M1–M6 里程碑与验收标准见 [docs/ROADMAP.md](docs/ROADMAP.md)。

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

## 3. 当前已实现（M1 + M1.5 + M2 + M3 + M4 + M5 + M6 演示收尾）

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
- Runbook DSL：`runbooks/*.yaml`（前置条件、爆炸半径、步骤、验证、回滚）；动作白名单 `k8s.get_rollout`、`k8s.rollout_undo`、`nginx.enable_maintenance`、`nginx.disable_maintenance`、`http.check`，参数限定 `namespace=dutyflow`、`deployment/upstream=market-query-svc` 与固定内部 URL；加载时校验并计算 `sha256`；内置 4 个预案（只读排查 / 打开维护页 / 回滚上一版本 / 关闭维护页）；
- 处置计划（dry-run）：事故页「可执行预案」→ 生成计划（保存预案快照 + 摘要，不产生副作用）→ `/runbook-runs/{id}` 展示爆炸半径、步骤、验证、回滚、原始快照；预案文件变化后拒绝执行（`runbook_changed`）；
- 四眼审批：提交审批后需 2 名不同审批人通过（`APPROVAL_QUORUM`，默认 2）；发起人/生成人不能审批自己的计划；同一审批人只能投一票（`(run_id, approver)` 唯一）；审批与执行窗口默认 30 分钟（`APPROVAL_TTL_SECONDS`），超时惰性标记 `expired`；
- 交易时段冻结：CST 周一至周五 `09:15–11:30`、`13:00–15:00` 对破坏性预案默认冻结——冻结窗口内**提交审批必须填写 break-glass 原因**（否则 `break_glass_reason_required`）；已通过但未带 break-glass 的计划，解冻前**请求执行会被 `freeze_blocked` 拦下**；管理员可按日期覆盖为「全天冻结 / 不冻结」并写审计；break-glass 仍须 2 名审批人且全程留痕；
- 审批队列 `/approvals`：待审批 / 已通过待执行 / 已请求执行 / 驳回或过期、历史计划、变更冻结窗口与覆盖管理；导航显示待审批数量徽标；
- 计划状态 `planned → pending_approval → approved | rejected | expired`，通过后可 `execution_requested`（M3 只负责请求；M4 由 k3s 执行器消费并真实执行）；
- 审计链新增 `runbook.planned`、`approval.requested`、`approval.approved`、`approval.rejected`、`runbook.execution_requested`、`runbook.expired`、`config.change_window_override`、`config.change_window_clear`；时间线新增 `runbook_*` 事件；本阶段不发 MQ 通知；

**K8s/Nginx 真实执行器与验证回滚（M4）**

- 异步执行：`POST /runbook-runs/{id}/execute` 只落 `execution_requested` 并写审计/事件；k3s 内 `executor`（`python -m app.executors.worker --loop`）轮询领取，状态机 `approved → executing → verifying → succeeded | rolled_back | failed`；计划页每 3 秒自动刷新进度，成功后停止轮询；
- 动作后端：K8s Deployment revision 读取与回滚（`rollout undo` 等价 patch，支持 `previous` 或指定 revision）、Nginx 维护页（ConfigMap `market-entry-conf` 的 `mode` + `maintenance.html`，reloader sidecar 每 2s 同步并 `SIGHUP`）、`http.check` 验证（状态码 + `max_duration_ms` + `attempts` + `interval_ms`）；白名单限定 `namespace=dutyflow`、`market-query-svc`；
- 执行回写：`runbook_run_steps` 记录每步 phase（step/verify/rollback）、结果、耗时、错误与 HTTP 样本；`runbook_runs` 记录 `execution_started_at/finished_at`、`execution_attempts`、`executed_by`、`verification_passed`、`execution_error`、`rollback_reason`、`rolled_back_at`；
- 失败自动回滚：验证不通过（如 `/quote` 1500ms 超过 800ms 阈值）→ 自动执行预案的 rollback 步骤（打开 Nginx 维护页）→ `rolled_back`；回滚也失败或无回滚定义 → `failed`；成功路径把未触发的回滚步骤标 `skipped`；执行器重启遗留的 `executing/verifying` 计划由 `recover_interrupted_runs` 标 `failed`（`interrupted=true`）；
- RBAC 最小权限：`deploy/k8s/10-rbac.yaml` 为 `dutyflow-executor` 仅授予命名空间 `dutyflow` 内 `pods` get/list、`apps/deployments` get/patch、`apps/replicasets` get/list、`configmaps` get/patch（仅 `market-entry-conf`）、`events` list；禁 secrets / pods-exec / delete / 跨 namespace；`m4_k8s_prepare.sh` 与 `smoke_m4.py` 含 `kubectl auth can-i` 自检；
- 并发与完整性：审批/执行请求用 `SELECT … FOR UPDATE` 行锁；执行器用 Redis 运行锁 + 条件 UPDATE + 单副本；审计链新增 `audit_chain_state` 单行状态 + 行锁，`004` 迁移回填老库；`verify` 同时核对状态行，删尾、删状态行、篡改均可发现；
- 告警链路：`market-query-svc` 的 `APP_VERSION` 作为直方图 `release` 标签（`/healthz` 返回 `version`，`DEFAULT_LATENCY_MS` 可配）；Prometheus 新增 `market-query-k8s` 抓取 `10.0.2.1:30002`，`HighLatency` 按 `release` 聚合、Alertmanager `group_by` 加 `release`，使每次版本演练生成新的告警组与事故；K8s 侧版本/延迟通过 `kubectl set env` 切换；
- 新增预案 `close-maintenance-page`（关闭维护页并验证入口 200 与 `/quote` 恢复）；`rollback-market-query` 验证 `/quote` 增加 800ms 耗时阈值；
- 界面：计划详情新增「执行回写」面板（总览、执行/验证/回滚三阶段逐步状态、HTTP 样本、耗时与错误）、`exec-live` 执行中提示、终态卡片（执行完成 · 验证通过 / 已自动回滚止损 / 执行失败）；审批队列统计改为「待审批 / 已通过待执行 / 执行队列 / 已终结」，历史计划显示执行者、耗时与回滚原因；
- 新增审计动作 `runbook.execution_started`、`runbook.execution_succeeded`、`runbook.execution_failed`、`runbook.rollback_started`、`runbook.execution_rolled_back`；时间线事件 `runbook_execution_started/succeeded/failed`、`runbook_rollback_started/succeeded/failed`、`runbook_execution_rolled_back`（M4 仍不发 MQ）。

**事故回放、人工复盘与证据包（M5）**

- 事故回放（只读）：`GET /api/v1/incidents/{id}/replay` 与页面 `/incidents/{id}/replay` 把「事故事件 + 计划/四眼审批 + 执行步骤与验证样本 + 治理动作（冻结覆盖、复盘更新、证据导出）+ 审计哈希明细」聚合为**五层有序时间线**（事件 / 审批 / 执行 / 治理 / 审计），每项带 UTC 与 CST（UTC+8）双时间；默认「全部」= 前四层叙事（不含审计层，避免哈希明细淹没处置故事），审计层单独切换；回放只读取已落库记录，**不会重新执行任何 K8s/Nginx 动作**，且不追加审计；
- 回放播放器（纯前端、无新框架）：上一步 / 播放·暂停 / 下一步 / 显示全部、五层过滤 chip、进度计数（`6 / 22`）、左右方向键切步、点击条目跳转；无 JS 时降级为完整静态时间线；页面不设自动轮询（避免打断回放），页脚随步骤更新；
- 复盘台账 `/replay`：统计（事故总数 / 待补充 / 复盘已完成 / 证据包导出）、按事故列出复盘状态（未填写 / 待补充 N 项 / 已完成）、导出次数与最近导出编号；事故页与回放页均有入口；
- 人工复盘：5 个字段（`impact_note` 影响补充、`root_cause` 根因分析、`response_review` 处置复盘、`action_items` 改进项、`owner` 复盘负责人），仅 `requester/admin` 可写（`PUT /api/v1/incidents/{id}/postmortem` 或回放页表单）；空字段显式标 `待补充`、**系统不编造**；Markdown 的摘要/影响事实/时间线/处置动作/验证与回滚证据/审计信息由已落库记录自动生成；保存写 `postmortem.updated` 审计，内容无变化不写审计；
- 复盘 Markdown：`GET /api/v1/incidents/{id}/postmortem.md`（`?download=1` 附件）输出 8 节（摘要 / 影响范围 / 时间线 / 根因分析 / 处置动作与验证 / 审计与证据 / 改进项 / 缺失项），可直接作为作品集附件；
- 证据包导出：`GET /api/v1/incidents/{id}/evidence?format=json|zip` 生成 **7 个文件**（`incident.json`、`timeline.json`、`runs.json`、`audit_incident.json`、`audit_chain.json`、`audit_verify.json`、`postmortem.md`）+ `manifest.json`（每个文件 SHA-256/字节数/类型、`bundle_sha256`、`manifest_sha256`、`audit_valid_at_export`、`audit_broken_at`、缺失字段）；**导出时重新校验整条审计链**并把结果写进 manifest 与导出记录；每次导出落 `evidence_exports` 行并追加 `evidence.exported` 审计；回放页与证据包面板展示最近 10 次导出记录；
- 完整性：导出的 `audit_chain.json` 含整链逐条 payload/哈希与 `audit_chain_state` 状态行；`audit_verify.json` 记录导出时点的校验结果；链被篡改后再次导出会标 `invalid` 并给出 `broken_at`；状态行缺失时 `audit_append_skipped=true` 仍可导出并明示「未能追加导出审计」；`tests/test_m5_replay.py` 13 例覆盖：回放分层/排序/双时区/只读、复盘待补充→补齐/权限/幂等/审计、证据 manifest 与 ZIP 哈希重算、篡改 `invalid+broken_at`、状态行缺失、404/401；
- 无新增 Compose 服务、无新环境变量、无新端口、无新中间件：新增 `app/services/{replay,postmortem,evidence}.py`、`app/api/replay.py`、`app/timeutil.py`、`sql/005_m5_postmortem.sql`（`incident_postmortems` + `evidence_exports` 两表）、`templates/{replay,replay_index}.html`、`app/static/{app.css,app.js}` 增量、`tests/test_m5_replay.py`、`scripts/smoke_m5.py`；回放/复盘/导出全部同步读写 MySQL，不经 MQ、不触发执行器。

**审计与安全（M1 / M1.5 / M3 / M4 / M5）**

- 审计链：`incident.created`、`incident.acknowledged`、`incident.resolved`、`alert.resolved`、`auth.login`、`auth.logout`、`runbook.*`、`approval.*`、`config.change_window_*`、M4 的 `runbook.execution_started/succeeded/failed`、`runbook.rollback_started`、`runbook.execution_rolled_back`、M5 的 `postmortem.updated`、`evidence.exported` 等动作追加 SHA-256 hash chain；`audit_chain_state` + 行锁保证并发不分叉，`GET /api/v1/audit/verify` 全链校验并定位首个异常记录；证据包导出时重新校验整链并把 `audit_valid_at_export` / `broken_at` 写入 manifest 与导出记录，篡改后导出标 `invalid` 且可定位；状态行缺失时导出仍落库并标 `audit_append_skipped=true`；回放/复盘读取不追加审计；
- 登录与会话（M1.5 / M3）：PBKDF2-HMAC-SHA256（600k 迭代）密码哈希；Redis 服务端会话 + `HttpOnly; SameSite=Lax` Cookie；未登录页面 303 到 `/login`、API 返回 401；登录/登出写入审计链；会话解析时再核对 `users` 表的角色与 `is_active`，停用账号/改密后旧会话失效；
- 控制台：事故值班台（统计、筛选、冻结状态、待审批横幅、审计链侧栏、服务分布、值班备忘、空状态）、事故详情（处置面板、可执行预案、本事故计划、告警明细、处置时间线、审计链存证、档案字段、回放与复盘入口）、处置预案库、处置计划详情、审批队列、**复盘台账 `/replay`、回放与复盘页（回放播放器 + 人工复盘 + 证据包导出与整链校验）**、登录页、404 页；15 秒快照轮询，发现变化才刷新（回放页不轮询）；移动端卡片式布局；统一「Ops Ledger」设计语言；

**演示收尾与作品包（M6）**

- **演示基线（A/B/C）**：A 已恢复（K8s 注入坏版本 → 真实告警建单 → 回滚计划/双人审批/执行 → 验证成功回滚到 v1-good → 告警恢复不关单 → 值班员 resolve → 复盘 5 字段 + 导出 ZIP）；B 待处置（`ErrorRateHigh` 告警 + `open-maintenance-page` 计划停在 0/2 待审批，用于展示四眼审批）；C 处理中（v3-bad → v4-bad 验证失败自动回滚 + Nginx 维护页 503 → `close-maintenance-page` 恢复入口 200 → 复盘只填 2 字段留 3 项待补充 → 导出 JSON）。终态：控制台 3 / 1 / 1 / 1，审批队列 `[1,0,0,3]`，`/replay` 3 / 2 / 1 / 2，审计链 valid（非交易时段约 39 条；交易时段多 2 条临时覆盖/清除，2026-12-30 云上实测 41 条），k3s 回到 v1-good，入口 200，临时覆盖已清空；
- **`scripts/demo_seed.py`**（宿主机上运行，仅标准库 + `kubectl`）：按真实业务路径造数，不直接写库；临时创建 Alertmanager 静默保护（6 分钟自动过期）避免真实告警多建事故，结束时等 Prometheus 中本批 `release` 告警清空；交易时段自动临时解除冻结并在 `finally` 清理；入口 0s 级造数约 1.5–2.5 分钟；
- **`scripts/reset_demo.py`**（容器内执行）：清空 11 张业务表、重置 `audit_chain_state` 为 GENESIS、清 Redis `dutyflow:*` 键、演示延迟与通知队列；`--clean-only` 只清空不造数；**仅用于演示/测试环境，不可对真实生产数据运行**；
- **`scripts/demo_reset.sh --yes`**：云端一键「清空 + 造数 + 释放覆盖 + 复位入口」，成功时打印终态；`--clean-only` 只重置；
- **`scripts/backup_mysql.sh` / `scripts/restore_mysql.sh`**：MySQL 逻辑备份到 `/opt/dutyflow-backup/dutyflow-m6-<时间戳>.sql`（校验非空、`Dump completed` 结尾、表数量与 SHA-256，权限 600；不自动清理旧备份，注意磁盘空间）；恢复前自动备份当前库、恢复后校验 healthz/readyz；演练步骤见 M6-DEMO-PLAYBOOK 第 5 节；
- **演示手册与作品包**：`docs/M6-DEMO-PLAYBOOK.md`（基线、重置/造数、5–8 分钟 6 段分镜与备用讲解点、备份恢复演练、安全组收紧、云端上线 7 步、排障）；`docs/POSTMORTEM_SAMPLE.md`（真实导出的复盘 Markdown 样例）；`docs/portfolio/ONE-PAGER.md`、`RESUME-BULLETS.md`、`INTERVIEW-QA.md`（一页纸 / 简历 bullet / 面试 22 问）；
- **CI**：`.github/workflows/tests.yml`——pytest（Python 3.11 / 3.12，SQLite + memory 后端）、`scripts/validate_runbooks.py`、`bash -n scripts/*.sh`、`python -m py_compile scripts/*.py`；
- **M5 Markdown 表格修复**：`postmortem.md` §5.3 的验证样本改为在步骤表之后以列表输出（原先插在表格行之间会截断表格），`tests/test_m5_replay.py` 增加表格完整性回归；M6 无新服务、无新端口、无新环境变量、无新迁移；

**验收与工具**

- 健康检查：`/healthz`、`/readyz`（数据库 + 去重存储）；
- `scripts/smoke_m1.py`：登录 + 建单/去重/审计链 10 步；`scripts/smoke_m2.py`：默认 12 步（真实延迟注入 → 告警 → 建单 → API/表单处置 → 告警恢复 → 通知落库 → 审计）；`scripts/smoke_m3.py`：14 步（角色登录、冻结窗口、生成 dry-run 计划、四眼审批、break-glass、角色边界、审计链、清除覆盖、登出重放拦截；**定位为本地/无执行器回归**）；`scripts/smoke_m4.py`：10 步真实链路验收（健康/匿名拦截 → 4 账号与 4 预案 → 管理员 force_open → 坏版本 + 真实告警建单 → 回滚计划/双人审批/并发执行请求 → 执行器回滚并验证成功 → 故障演练（回滚到坏版本）验证失败自动回滚 + 维护页 503 → 复位并用 `close-maintenance-page` 恢复入口 200 → RBAC 8 条 can-i → 清理覆盖/登出/审计链 valid；需云上 k3s + `kubectl`）；`scripts/smoke_m5.py`：10 步（匿名拦截 → 管理员/演示账号登录 → 自动选一条含执行步骤的事故 → 回放 API 五层/排序/双时区/只读 → 回放页/台账/Markdown → approver2 只读越权边界 → oncall 保存复盘/422/幂等/审计 → 导出 JSON 与 ZIP 并重算 manifest/bundle 哈希 → format/404 校验 → 登出重放拦截 + 最终整链校验；仅标准库、不触发 K8s/Nginx、可重复运行，本地 SQLite 也可跑通）；
- `scripts/seed_users.py`：创建/重置演示角色账号（`--demo` 默认复用 `deploy/demo_users.txt` 中已有密码，保持固定；文件不存在才随机生成；`--rotate` 才轮换；600 权限、已 gitignore）；`scripts/validate_runbooks.py`：校验预案并输出 `sha256`；`scripts/m3_prepare.sh`：云端迁移 + 复用/生成演示账号 + 拷回凭据文件（默认不轮换）；
- `scripts/set_admin_password.py`：生成/重置管理员密码；`scripts/m2_prepare.sh`：从 `.env` 派生 Alertmanager token 文件；`scripts/migrate.py`：迁移记账（001–005）；`scripts/m2_trigger_latency.py`：注入延迟并压测 `/quote`；`scripts/send_test_alert.sh`：手工模拟告警；
- `scripts/m4_k3s_install.sh`：Rocky 9 上安装固定版本 k3s（`--disable traefik`、镜像加速、`--dry-run`）；`scripts/m4_k8s_prepare.sh`：构建/导入镜像、生成 Secret `dutyflow-runtime`、apply `deploy/k8s`、rollout、10 条 can-i 与连通性自检；`scripts/validate_runbooks.py` 覆盖 4 个预案；
- M6：`scripts/demo_seed.py`（造 A/B/C 演示基线，临时 Alertmanager 静默 + 超时兜底 + finally 复位）、`scripts/reset_demo.py`（清 11 张业务表 + 重置审计链 + 清 Redis/MQ/延迟；`--yes`/`--dry-run`/`--clean-only`/`--skip-*`）、`scripts/demo_reset.sh`（宿主机包装：清空 + 造数；`--clean-only` 只清空）、`scripts/backup_mysql.sh` / `scripts/restore_mysql.sh`（备份到 `/opt/dutyflow-backup/`、恢复前自动备份、恢复后健康校验）；
- 自动化测试：`pytest` 177 passed（M1 6 + M1.5 9 + M2 24 + M3 13（含演示凭据固定性 3）+ M4 89（审计并发 6 + 执行器/DSL 65 + 引擎/并发/页面 18）+ M5 13（回放/复盘/证据/篡改/缺状态行/权限/404；含 Markdown 表格完整性回归）+ M6 23（演示重置 9 + 演示造数 12（含告警恢复保持 acknowledged、入口恢复探测的回归）+ 造数内存端到端 2））。

> 尚未实现（按路线图推进）：Grafana/Loki 看板与日志聚合、真实 IM 通知、5–8 分钟演示视频、安全组 SSH 限源/HTTP 80 收紧、`git tag v1.0`、简历定稿。M6 的演示基线已在云端验收（重置/造数/备份脚本、8 个主机证据、16 张公网只读重放截图与验收记录），分镜手册、作品包三件套与 CI 已就绪（见 3 节「演示收尾与作品包」）。M4 已落地 k3s 执行面（`market-query-svc`、`market-entry`、`executor`），M5 在同一架构上补齐回放/复盘/证据包（未新增服务），M6 未改运行架构；控制面（FastAPI/控制台）、数据面（MySQL/Redis/RabbitMQ）与 Prometheus/Alertmanager 仍在 Compose（见 4.1/4.2）。

## 4. 架构

### 4.1 当前运行架构（Compose 控制面 + k3s 执行面，M4；M5 复用）

```text
值班员浏览器
  ├─ http://<IP>:8080  ─▶ Compose nginx ─▶ app:8000 (FastAPI + 控制台) ─▶ MySQL / Redis / RabbitMQ
  │                                          ▲                │
  │  Alertmanager :9093 ──webhook────────────┘                │ 提交后 best-effort 发布事件
  │      ▲                                                     ▼
  │  prometheus:9090 ◀── /metrics 5s ── market-query-svc:9102  dutyflow.events (topic)
  │      ▲                                  ▲                  ├─ incident.events (TTL 24h)
  │      │ HighLatency (P99>0.8s, for 15s)  │ /admin/latency   └─ notifications ─▶ notifier ─▶ MySQL
  │      │                                   └─ Compose 演示服务（M2 回归；release=compose）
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

公网只暴露 `8080`（控制台）与 `30080`（行情入口 / 维护页）；`30002`、MySQL/Redis/RabbitMQ、Prometheus/Alertmanager 一律不暴露公网。云上 MySQL/Redis 绑定 `10.0.2.1`（`.env` 的 `DUTYFLOW_DATA_BIND=10.0.2.1`）供 k3s 内 executor 访问，安全组不放行 3306/6379。

登录链路（M1.5 / M3）：`POST /login` 先查 `users` 表（或 `.env` 内置管理员）校验 PBKDF2 密码哈希 → 生成随机会话 ID → Redis `dutyflow:session:<sid>` 存 `[username, password_fp]`（TTL 12h）→ 写 `HttpOnly; SameSite=Lax` Cookie；后续请求由中间件查 Redis，再按 `users` 表核对角色与 `is_active`（停用/改密后旧会话失效），把 `Principal` 放入 `request.state`。

Compose 仍为 9 个服务（mysql/redis/rabbitmq/app/nginx/notifier/prometheus/alertmanager/market-query-svc），`runbooks/*.yaml` 启动时加载；M3 的 `users`、`runbook_runs`、`runbook_approvals`、`freeze_overrides`、M4 的 `runbook_run_steps`、`audit_chain_state` 与 M5 的 `incident_postmortems`、`evidence_exports` 都在 MySQL。M4 新增 k3s 执行面：`deploy/k8s/` 下 3 个 Deployment（`market-query-svc`、`market-entry`（nginx + reloader sidecar，NodePort 30080）、`executor`（复用 `dutyflow-app:local` 镜像，入口 `python -m app.executors.worker --loop`））；维护页开关是 ConfigMap `market-entry-conf`；`dutyflow-runtime` Secret 由 `m4_k8s_prepare.sh` 运行时从 `.env` 生成（不入 Git）。**M5 不新增服务/端口/环境变量**：回放、复盘与证据导出全部在 `app` 内同步读写 MySQL，仅重建 `app` 镜像并执行迁移 `005`。

### 4.2 混合架构与后续（M5 已落地；M6 不改架构；详细拆分见 ROADMAP）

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

> M4 已按「Compose 控制面 + k3s 执行面」落地：K8s 侧运行 `market-query-svc`、`market-entry`、`executor`，控制面/数据面/观测仍在 Compose；**M5 已在此基础上落地回放、复盘与证据包**（无新服务，只加两张表与 app 内模块）；**M6 做演示收尾（重置/造数、备份恢复、分镜、作品包、CI），不改运行架构**；Grafana/Loki、真实 IM、HTTPS/限流仍为可选项。

### 4.3 组件分工（已用 / 目标阶段）

| 组件 | 在系统中的职责 | 当前状态 | 目标里程碑 |
| --- | --- | --- | --- |
| **Nginx** | 双入口：Compose `nginx`（8080→控制台 `app:8000`，Alertmanager webhook 也经它转发）；k3s `market-entry`（NodePort 30080→行情 `market-query-svc`，维护模式返回 503 + 维护页） | M1–M3 控制台入口；**M4 已落地** K8s 维护页降级（ConfigMap `market-entry-conf` + reloader sidecar） | M6 未做 HTTPS/限流/灰度（可选） |
| **MySQL 8.0** | 事故、告警、时间线、审计链（含登录/登出/计划/审批/执行/复盘/导出）、通知、用户/角色、Runbook 计划与快照、审批记录、冻结覆盖、执行步骤、审计链状态、人工复盘与证据导出记录等强一致数据 | **13 张业务表** + `schema_migrations`：M1–M3 的 9 表 + M4 的 `runbook_run_steps`、`audit_chain_state`（`runbook_runs` 扩展执行字段）+ **M5 的 `incident_postmortems`、`evidence_exports`** | M6 保持 |
| **Redis 7** | 多角色会话（`dutyflow:session:<sid>`）、告警去重（SET NX EX）、执行器运行锁（`dutyflow:executor:lock:<run_id>`）、后续限流 | 已用于去重 + 会话（M3）+ 运行锁（M4，`LOCK_BACKEND=redis`）；M6 重置脚本清 `dutyflow:*` | M6 未加限流（可选） |
| **RabbitMQ** | 事件总线：事故事件、通知、异步消费者；比 Kafka 更省资源，适合 4C8G | **M2 已接主链路**（`dutyflow.events` + notifier）；M3/M4 的计划/审批/执行事件只进时间线与审计，未发 MQ；**M5 未使用 MQ**（回放/复盘/导出均为同步 DB 读/写）；M6 重置脚本 purge 两个队列 | M6 未接真实 IM（可选） |
| **Docker / Compose** | 构建镜像、控制面/数据面/观测一键部署；执行面镜像经 `docker save → k3s ctr images import` 导入 k3s | Compose 8+1 服务（含 M2 回归用 Compose `market-query-svc`）+ k3s 3 工作负载；M4 新增 `DUTYFLOW_DATA_BIND` 绑定私网；**M5 仅重建 `app` 镜像并重启 `nginx`**；M6 仍只重建 `app` | M6 作品包与 CI 已固化（`docs/portfolio/`、`.github/workflows/tests.yml`） |
| **Kubernetes** | 执行面：`market-query-svc`、`market-entry`、`executor`；ServiceAccount + RBAC 限定执行器只能操作指定资源；rollout undo / 维护页真实止损 | **M4 已接入并完成云端验收**（2026-12-28，云上单节点 k3s v1.37.4+k3s1；本地 3 节点 kubeadm 未用于本轮验收）；M5 不改 K8s 清单 | M6 保持 |
| **Prometheus + Alertmanager** | 采集 Compose 与 K8s 两处指标、触发/恢复 `HighLatency` 告警并回调 DutyFlow；按 `release` 分组 | **M2 已接入**；**M4 扩展** job `market-query-k8s`（`10.0.2.1:30002`）、`release` 标签聚合、`group_by` 加 `release`；M6 造数脚本临时静默 + 等待告警清空 | M6 未做 Grafana（可选） |
| **market-query-svc** | 合成行情演示服务：`/quote`、`/admin/latency`、`/metrics`、`/healthz`；`APP_VERSION` 作 `release` 标签、`DEFAULT_LATENCY_MS` 可配；K8s 内可切版本/延迟 | M2 Compose（127.0.0.1:9102，回归用）；**M4 k3s Deployment** + NodePort 30002（仅内网/本机） | 被测服务 |
| **notifier** | 独立消费者：消费 `notifications` 队列，幂等落库并打印模拟值班群消息 | **M2 已接入**；M3/M4 计划/执行事件暂未发 MQ | M6 未接真实 IM（可选） |
| **Grafana / Loki** | 看板与日志聚合，辅助演示与排障 | 未做（M6 可选项，已砍）；现有 Prometheus 指标 + 容器日志 + 审计链可支撑演示 | 可选 |
| **ConfigMap / Nacos** | 配置与 Runbook 参数、交易时段、告警阈值；M4 用 ConfigMap 控制维护页、Secret 注入运行时连接串 | `.env`、`runbooks/*.yaml`、库内冻结覆盖；**M4**：`market-entry-conf`（维护页）、`dutyflow-runtime` Secret（脚本运行时生成，不入库） | Nacos 可选 |
| **Vault / SealedSecrets** | 生产密钥管理 | 暂用 `.env`（600）与运行时生成的 K8s Secret；未引入 Vault | 可选 |

> M1.5 的登录没有引入额外组件：`app/auth.py`（PBKDF2 哈希与 `next` 校验）、`app/sessions.py`（Redis/内存会话存储）与 `app/main.py` 中间件完成；Redis 不可用时按未登录处理（fail closed）。M2 的 MQ 通知没有接真实 IM，只落库 + 日志。M3 同样没有新增服务：`app/runbooks.py`（DSL 加载与校验）、`app/services/users.py`（角色/鉴权）、`app/services/change_window.py`（冻结窗口）、`app/services/runbook_workflow.py`（计划/审批/执行请求状态机）与 4 张新表完成；审批/冻结数据全部落 MySQL，Redis 只承担会话与去重。 M4 也没有新增 Compose 常驻服务：执行器以 k3s Deployment 运行（复用 app 镜像），新增 `app/executors/`（k8s/nginx/httpcheck/engine/worker/locks/nginx_reloader）、`deploy/k8s/`、`sql/004_m4_executor.sql`、`runbooks/close-maintenance-page.yaml`；K8s 侧 `market-query-svc` 与 Compose 侧同名演示服务并存（后者供 M2 回归）。**M5 同样没有新增服务/端口/环境变量**：`app/services/{replay,postmortem,evidence}.py`（回放聚合、复盘与 Markdown、证据包与 manifest）、`app/api/replay.py`、`app/timeutil.py`（CST 双时区）、`sql/005_m5_postmortem.sql`（`incident_postmortems`、`evidence_exports`）、`templates/{replay,replay_index}.html` 与 `app/static/{app.css,app.js}` 增量；回放/复盘/导出全部同步落 MySQL，不经 MQ、不调用执行器/K8s。**M6 同样没有新增服务/端口/环境变量/迁移**：新增 `scripts/{demo_seed.py,reset_demo.py,demo_reset.sh,backup_mysql.sh,restore_mysql.sh}`、`tests/test_m6_{demo_reset,demo_seed,demo_seed_e2e}.py`、`docs/{M6-DEMO-PLAYBOOK,POSTMORTEM_SAMPLE}.md`、`docs/portfolio/` 与 `.github/workflows/tests.yml`；`reset_demo.py` 在 `app` 容器内执行，`demo_seed.py` 在宿主机用 `kubectl` + 本地 HTTP API 走真实业务路径造数。

## 5. 快速开始

### 5.1 云主机 / 任意带 Docker 的 Linux（推荐，正式验收路径）

前置：Linux（Rocky 9 / Ubuntu 22.04+），4C8G 推荐（最低 2C4G 较紧），已装 Docker 与 Compose v2；安全组放行 22、8080，M4 另需 **TCP 30080**（行情入口 / 维护页）；**不要放行 30002 / 3306 / 6379 / 5672 / 15672 / 9090 / 9093 / 9102 / 6443**。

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

# —— M4（k3s 执行面；不做则执行请求会停在 execution_requested）——
echo "DUTYFLOW_DATA_BIND=10.0.2.1" >> .env   # 数据面改绑私网，供 k3s 内 executor 访问
docker compose up -d mysql redis && ss -lntp | grep -E "3306|6379"   # 应显示 10.0.2.1
# 阿里云安全组放行 TCP 30080 后：
sudo bash scripts/m4_k3s_install.sh --dry-run
sudo bash scripts/m4_k3s_install.sh
sudo bash scripts/m4_k8s_prepare.sh
docker compose exec app python scripts/migrate.py   # 应用 004_m4_executor.sql
python3 scripts/smoke_m4.py 2>&1 | tee docs/evidence/M4-smoke.txt   # 约 5–8 分钟；输出 M4 SMOKE PASSED

# —— M5（回放 / 复盘 / 证据包；无新服务、无新环境变量、无新端口）——
docker compose up -d --build app
docker compose restart nginx                      # app 重建后必须重启 nginx，避免 502
docker compose exec app python scripts/migrate.py   # 应用 005_m5_postmortem.sql（incident_postmortems / evidence_exports）
python3 scripts/smoke_m5.py 2>&1 | tee docs/evidence/M5-smoke.txt   # 约 40–90 秒；输出 M5 SMOKE PASSED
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

**从 M3 升级到 M4（已有 `/opt/dutyflow`、`.env` 与 M3 验收数据）**：

```bash
cd /opt/dutyflow
mkdir -p /opt/dutyflow-backup
mv docs/evidence/M2-* docs/evidence/M3-* /opt/dutyflow-backup/ 2>/dev/null || true   # 云上未入库的历史证据先挪走
git fetch https://github.com/2088194197-boop/dutyflow.git main
git merge --ff-only FETCH_HEAD
# 数据面改绑私网（k3s 内 executor 通过 10.0.2.1 访问 MySQL/Redis）
grep -q "^DUTYFLOW_DATA_BIND=" .env && sed -i "s/^DUTYFLOW_DATA_BIND=.*/DUTYFLOW_DATA_BIND=10.0.2.1/" .env || echo "DUTYFLOW_DATA_BIND=10.0.2.1" >> .env
docker compose up -d --build
docker compose restart nginx
docker compose up -d mysql redis
ss -lntp | grep -E "3306|6379"                    # 预期 10.0.2.1:3306 / 10.0.2.1:6379
docker compose exec app python scripts/migrate.py # 应用 004_m4_executor.sql
# 阿里云安全组放行入方向 TCP 30080（0.0.0.0/0）；不要放行 30002 / 3306 / 6379 / 6443
sudo bash scripts/m4_k3s_install.sh --dry-run
sudo bash scripts/m4_k3s_install.sh
sudo bash scripts/m4_k8s_prepare.sh
python3 scripts/smoke_m4.py 2>&1 | tee docs/evidence/M4-smoke.txt
```

> 云上装好 M4 后**不要再用 `smoke_m3.py` 作验收**：常驻 executor 会在数秒内领取执行请求，`smoke_m3.py` 中「执行后仍停在 `execution_requested`」的断言会产生竞态；云上用 `smoke_m4.py`，`smoke_m3.py` 定位为本地/无执行器回归。M4 完整步骤、证据归档、排障与回滚见 [docs/M4-EXECUTOR.md](docs/M4-EXECUTOR.md) 第 12–13 节与 [docs/M4-K3S-INSTALL.md](docs/M4-K3S-INSTALL.md)。

**从 M4 升级到 M5（已有 `/opt/dutyflow`、k3s 执行面与 M4 验收数据）**：

```bash
cd /opt/dutyflow
mkdir -p /opt/dutyflow-backup
# 1) 先备份数据库与挪走云上未入库的旧证据（避免未跟踪文件挡住 merge）
docker compose exec -T mysql sh -c 'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction dutyflow' > /opt/dutyflow-backup/dutyflow-m4-$(date +%Y%m%d-%H%M).sql
mv docs/evidence/M4-* /opt/dutyflow-backup/ 2>/dev/null || true
# 2) 同步代码（GitHub 偶发超时/HTTP2 错误时加 -c http.version=HTTP/1.1 重试；确认 git log -1）
git -c http.version=HTTP/1.1 fetch https://github.com/2088194197-boop/dutyflow.git main
git merge --ff-only FETCH_HEAD
git log --oneline -1
# 3) 只重建 app（M5 不改 k3s 清单/镜像导入），重启 nginx 重新解析 upstream
docker compose up -d --build app
docker compose restart nginx
# 4) 应用迁移 005 并确认就绪
docker compose exec app python scripts/migrate.py
curl -sS http://127.0.0.1:8080/readyz
# 5) M5 验收（只写所选事故的复盘与 2 次导出，可重复运行；不要跑 smoke_m3/m4）
python3 scripts/smoke_m5.py 2>&1 | tee docs/evidence/M5-smoke.txt   # 约 40–90 秒；输出 M5 SMOKE PASSED
```

> M5 验收用 `smoke_m5.py`（不触发 K8s/Nginx 动作，无需安全组变更）：脚本会自动挑选最新且含执行步骤的事故（也可 `--incident-id N` 指定），补齐这份事故的复盘、导出 JSON 与 ZIP、校验 manifest/整链并做越权与登出检查；它只新增 4 次登录审计 + 1 次复盘更新（首次）+ 2 次导出审计，不动事故状态与执行器。想保留某次演示的「待补充」状态给面试演示，可先截图再跑，或跑完后手动清空字段（保存空值即清空并写 `postmortem.updated`）。M5 完整步骤、人工验收清单、证据归档、排障与回滚见 [docs/M5-REPLAY-POSTMORTEM.md](docs/M5-REPLAY-POSTMORTEM.md) 第 11–12 节。

> **演示账号密码**：`m4_k8s_prepare.sh` 不会改账号；`m3_prepare.sh` 默认复用 `/opt/dutyflow/deploy/demo_users.txt` 中已有值、不轮换（`--rotate` 才轮换）。固定演示密码只保存在服务器与本地 `deploy/demo_users.txt`（600 权限、已 gitignore），**不写进仓库/文档**；管理员 `opsadmin` 的密码哈希在 `.env`。

**M6：云端演示数据重建与备份恢复（在 M5 已验收的云主机上）**：

> **状态（2026-12-30）：已完成云端验收。** 云上 `/opt/dutyflow` 为 `2809470`；本次只同步脚本/文档并重跑 `demo_reset.sh --yes`（**无需 rebuild/迁移**），第四次成功：A `INC-20261230-2FF4FA`（succeeded + ZIP `EV-20261230-CAB596`）、B `INC-20261230-34A1EE`（0/2 待审批）、C `INC-20261230-8F83A6`（自动回滚 1504ms + 恢复 + JSON `EV-20261230-C54768`），审计链 41 条 valid、入口 `v1-good`、临时覆盖/静默已清。8 个 `M6-*` 主机证据与 16 张只读公网重放截图 `docs/evidence/ui/cloud-m6/` 已归档，记录见 [docs/evidence/M6-cloud-acceptance.md](docs/evidence/M6-cloud-acceptance.md)。**GitHub 直连 `git fetch` 失败时**（`RPC failed` / timeout / `Already up to date` 但 HEAD 未变）：本地 `git bundle create D:\dsh\dutyflow-m6fix.bundle main "^b3afdc5"` → `scp` 到 `/opt/` → 云上 `git fetch /opt/dutyflow-m6fix.bundle main:refs/remotes/bundle/main && git merge --ff-only bundle/main`，并用 `git log --oneline -1` 确认 HEAD（不要只看 merge 输出）。

```bash
cd /opt/dutyflow
mkdir -p /opt/dutyflow-backup
# 0) 挪走旧证据（未跟踪文件会挡住 ff merge），同步代码并确认 HEAD
mv docs/evidence/M5-* /opt/dutyflow-backup/m5-cloud/ 2>/dev/null || true
git -c http.version=HTTP/1.1 fetch https://github.com/2088194197-boop/dutyflow.git main
git merge --ff-only FETCH_HEAD
git log --oneline -1
# 1) 只重建 app（M6 不改 k3s、无迁移、无新服务/端口/环境变量），并重启 nginx 重新解析 upstream
docker compose up -d --build app
docker compose restart nginx
# 2) 备份当前库（M5 验收数据）；恢复演练：bash scripts/restore_mysql.sh <备份.sql> --yes
bash scripts/backup_mysql.sh
# 3) 一键重置 + 重建演示基线（约 2–2.5 分钟；会清空业务数据/审计链/Redis 会话并重建 A/B/C 三个事故）
export PATH=/usr/local/bin:$PATH
bash scripts/demo_reset.sh --yes 2>&1 | tee docs/evidence/M6-demo-reset.txt
# 4) 采集 M6 证据（示例；/api/v1/audit/verify 与 /api/v1/config/change-window 需登录会话，未登录会 401，不单独采集）
docker compose ps > docs/evidence/M6-compose.ps.txt
kubectl -n dutyflow get pods,svc,deploy -o wide > docs/evidence/M6-k8s-workloads.txt
curl -sS http://127.0.0.1:8080/healthz > docs/evidence/M6-healthz.json
curl -sS http://127.0.0.1:8080/readyz > docs/evidence/M6-readyz.json
curl -sS http://127.0.0.1:30080/ > docs/evidence/M6-entry.json
docker compose logs --tail=300 app > docs/evidence/M6-app.log
bash scripts/backup_mysql.sh --tag m6-demo 2>&1 | tee docs/evidence/M6-backup.txt
ls -lh docs/evidence/M6-*
```

> `demo_reset.sh` 需要 `--yes`；会清空 11 张业务表并把审计链归零（`audit/verify` 仍 valid），所有浏览器会话失效、需重新登录（演示账号见 `deploy/demo_users.txt`，管理员见 `.env`）；**只用于演示/测试环境**。`demo_seed.py` 会临时创建 Alertmanager 静默（6 分钟自动过期）并等待 Prometheus 中本批 `release` 告警清空，被中断时先 `bash scripts/demo_reset.sh --yes --clean-only` 再重跑。期望终态：控制台 3 / 1 / 1 / 1、审批队列 `[1,0,0,3]`、`/replay` 3 / 2 / 1 / 2、k3s v1-good、入口 `http://47.106.37.90:30080/` 返回 200 JSON、审计链 valid（非交易时段约 39 条；交易时段多 2 条临时覆盖/清除，本次 10:30 CST 实测 41 条）。5–8 分钟演示分镜、备份恢复演练与安全组收紧见 [docs/M6-DEMO-PLAYBOOK.md](docs/M6-DEMO-PLAYBOOK.md) 第 4–7 节；本次云端验收（含四次造数历程、证据表与 16 张截图）见 [docs/evidence/M6-cloud-acceptance.md](docs/evidence/M6-cloud-acceptance.md)。

**从 M1.5 及更早版本升级**：先按 [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md) 第 6 节设置管理员凭据，再按 [docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md) 第 9 节升到 M2，按上面的 M2 → M3 步骤升到 M3，再按 M3 → M4 步骤升到 M4，最后按 M4 → M5 步骤执行。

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
# M5 回放/复盘/证据包（会写 dev.db；可指定 --incident-id）
$env:DUTYFLOW_ADMIN_PASSWORD='<管理员密码>'
.\.venv\Scripts\python.exe scripts\smoke_m5.py --base-url http://127.0.0.1:8000
```

说明：SQLite + `memory` 去重/会话/事件总线只用于无 Docker 时跑通界面与状态机；**Redis 去重与会话、MySQL 建表与迁移、Nginx 入口、Prometheus/Alertmanager 真实告警链路、RabbitMQ 通知必须在 Docker Compose 环境验收**（`smoke_m2.py` 默认模式会调用真实 `m2_trigger_latency.py` 并等待真实告警）。`smoke_m3.py` 是纯状态机/HTTP 流程（不依赖真实告警），本地 SQLite 也能完整跑通 14 步；演示账号密码固定保存在 `deploy/demo_users.txt`（`seed_users.py --demo` / `m3_prepare.sh` 默认复用，不会每次轮换；`--rotate` 才轮换）。`scripts/set_admin_password.py` 交互输入密码（不回显）；也可用 `--generate` 生成一个强密码。M4 的本地验证不依赖真实 K8s：`pytest` 用 FakeExecutors 覆盖执行器/回滚/并发（`tests/test_m4_*.py`）；`scripts/smoke_m4.py` 需要云上 k3s 与 `kubectl`，本地 Windows 不运行。**M5 的本地验证同样不依赖 K8s/MQ**：`pytest` 的 13 个 M5 用例与 `smoke_m5.py` 只读写数据库与 HTTP；`smoke_m5.py` 会真实写入所选事故的复盘与两次导出（本地 dev.db 会被修改，云端验收即以此留痕）。M6 的 `reset_demo.py`/`demo_seed.py` 依赖 MySQL/Redis/RabbitMQ/Compose 演示服务与 `kubectl`（云端运行），本地 Windows 用 pytest 覆盖 23 例（重置 dry-run/确认/清表/状态行/Redis 失败容错 9 例、造数参数/静默/超时/预检/终态/复位 12 例、FakeWorld+FakeKubectl 全链路内存端到端 2 例）；**`reset_demo.py` 会不可逆清空业务数据，只用于演示/测试环境**，且清 `dutyflow:session:*` 会让所有浏览器会话失效。另：`.github/workflows/tests.yml` 在 GitHub Actions 上跑 pytest（3.11/3.12，SQLite + memory 后端）、runbook 校验、`bash -n` 与 `py_compile`；MySQL/Redis/RabbitMQ/k3s 真实链路仍以云端 smoke 与验收为准。

### 5.3 自动化测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
# 2026-12-25：129 passed, 1 warning（StarletteDeprecationWarning: httpx → httpx2，可忽略）
# 2026-12-28：141 passed, 1 warning（含上云后加固：plan API 空 body、worker 读事务、K8s 序列化与错误详情）
# 2026-12-29：154 passed, 1 warning（M5：回放/复盘/证据包 13 例）
# 2026-12-29：177 passed, 1 warning（M6：23 例=重置 9 + 造数 12 + 内存端到端 2；含告警恢复保持 acknowledged、入口恢复探测的回归；M5 Markdown 表格完整性回归）
```

测试环境：SQLite 临时库 + 内存去重/会话/事件总线 + 测试 token；覆盖建单/去重、webhook 401、resolved-only 忽略、不同告警组建两单、审计篡改检测、health/ready、登录/登出、匿名拦截与 401、`next` 站内校验、旧 Cookie 重放、登录登出审计、404 页、安全头与 CSP、静态资源缓存，M2 的状态机（ack/resolve/409/隐式确认/备注/actor 不可伪造/审计/事件）、告警恢复（更新告警、事件、审计、不自动关单、幂等）、通知消费幂等与坏消息处理、事件发布失败不影响业务、迁移脚本、演示服务接口与延迟注入，以及 M3 的 Runbook DSL 校验（非法动作/越界参数/必填验证与回滚/步骤 id 唯一）、冻结窗口（交易时段边界/周末/覆盖优先级）、计划生成与前置条件、四眼审批（自审禁止/重复投票/驳回/过期/break-glass）、角色 API 边界（403/409）、计划详情页与审批队列页面、审计与时间线事件，演示凭据固定性（`--demo` 复用不轮换 / 自定义文件 / `--rotate` / 短密码拒绝），以及 M4 的执行器/回滚/并发：审计 20 线程并发、删尾与状态行不一致、payload 篡改；`http.check` 重试与耗时阈值、动作白名单；K8s fake 的 revision 选择/回滚 patch/越界；Nginx 维护页渲染/patch 与 reloader 同步；engine 成功 / 验证失败自动回滚 / 回滚也失败 / 无回滚 failed / 步骤失败跳过；worker 并发只成功一次、孤儿回收、请求过期；审批与执行请求并发（行锁）；计划页 `data-watch-url` 自动刷新与终态移除；审批队列统计与历史；以及 M5 的回放/复盘/证据：匿名拦截与 404、成功与回滚链路的时间线分层/排序/UTC-CST 双时区/验证样本/只读不追加审计、回放页无自动轮询与无 JS 降级内容、复盘台账三种状态、复盘保存权限（requester/admin）与 422 校验/幂等/清空/审计、Markdown 待补充→补齐、证据 JSON 7 文件哈希重算与 ZIP 8 项、manifest/bundle 哈希与导出审计、导出时篡改→`invalid+broken_at`、审计链状态行缺失→`audit_append_skipped`、format 校验与 401/404。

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
| GET | `/api/v1/runbook-runs?limit=50`、`/api/v1/runbook-runs/{id}` | 处置计划列表 / 详情（含当前用户 `can`、审批记录、时间线、审计、快照；M4 起另含 `steps` 执行步骤回写、`step_counts`、`verification_passed`、`execution_error`、`rollback_reason` 等执行字段）；**需登录** |
| POST | `/api/v1/runbook-runs/{id}/request-approval`、`/approve`、`/reject`、`/execute` | 计划状态流转：提交四眼审批 / 审批通过 / 驳回 / 请求执行；自审 403、重复投票 409、冻结 409、过期 409；可选 JSON body `{"note": "..."}`；**`/execute` 只把计划落为 `execution_requested`（200），由 k3s 执行器异步领取，两个并发请求只有一个成功**；**需登录** |
| GET | `/api/v1/incidents/{id}/replay` | M5 事故回放（只读）：五层时间线（事件/审批/执行/治理/审计）、UTC+CST 双时区、runs 快照、审计整链校验状态、复盘与最近导出；**需登录**；不追加审计、不触发执行器 |
| GET | `/api/v1/incidents/{id}/postmortem.md` | M5 复盘 Markdown（8 节；缺失人工字段标「待补充」）；`?download=1` 以附件下载；**需登录** |
| PUT | `/api/v1/incidents/{id}/postmortem` | M5 保存人工复盘：5 字段（`impact_note`/`root_cause`/`response_review`/`action_items` ≤4000 字、`owner` ≤64）；仅 requester/admin（其他角色 403）；未知字段/超长 422；写 `postmortem.updated` 审计，内容无变化不写审计；**需登录** |
| GET | `/api/v1/incidents/{id}/evidence?format=json|zip` | M5 证据包导出：7 文件 + manifest（每文件 SHA-256、`bundle_sha256`、`manifest_sha256`、`audit_valid_at_export`、`broken_at`）；**导出时重新校验整条审计链**、落 `evidence_exports` 并追加 `evidence.exported` 审计；`format` 仅 `json`/`zip`（否则 422）、`?download=1` 附件；**需登录**；GET 带副作用且非幂等（每次导出新增记录与审计） |
| GET | `/api/v1/config/change-window` | 当前冻结状态、下一次切换、未来 14 天人工覆盖；**需登录** |
| PUT / DELETE | `/api/v1/config/change-window/override` | 管理员设置/清除某日冻结覆盖（`effective_date` 缺省=今天 CST、`mode=force_frozen/force_open`、`note`）；非管理员 403；**需登录** |
| POST | `/login` | 控制台登录（表单 `username`、`password`、`next`）；账号来自 `users` 表或 `.env` 管理员；成功 303 + `Set-Cookie: dutyflow_session`，失败 401；公开 |
| GET | `/logout` | 注销：删除 Redis 会话 + 写 `auth.logout` 审计 + 清 Cookie；303 回 `/login` |
| GET | `/healthz` | 存活检查；公开 |
| GET | `/readyz` | 就绪检查：`database`、`dedupe`、`dedupe_backend`；异常返回 503；公开 |
| POST | `/incidents/{id}/acknowledge`、`/incidents/{id}/resolve` | 控制台表单入口（`note` 表单字段；需值班员/管理员）；成功 303 回详情并带 `?notice=acked` 或 `resolved`，冲突带 `?notice=already_acknowledged` 或 `already_resolved`；未登录 303 到登录页 |
| GET | `/`、`/incidents/{id}` | 值班控制台与事故详情页（含可执行预案、本事故计划）；未登录 303 到 `/login?next=...` |
| GET | `/runbooks`、`/runbook-runs/{id}`、`/approvals` | 处置预案库、处置计划详情、审批队列（含变更冻结窗口与管理员覆盖）；未登录 303 到登录页 |
| GET | `/replay`、`/incidents/{id}/replay` | M5 复盘台账（事故复盘状态/导出次数/审计链校验）与回放+复盘+证据包页面（播放器、人工复盘表单、导出与校验面板）；未登录 303 到登录页；回放页不自动轮询 |
| POST | `/incidents/{id}/runbooks/{name}/plan`、`/runbook-runs/{id}/request-approval`、`/approve`、`/reject`、`/execute` | 控制台表单入口，成功 303 回计划页并带 `?notice=...`；错误码回显（如 `freeze_blocked`、`self_approval_forbidden`、`duplicate_approval`） |
| POST | `/runbooks/change-window/override`、`/runbooks/change-window/clear` | 管理员表单：设置/清除当日冻结覆盖；非管理员 303 回审批队列带 `?notice=forbidden_role` |
| POST | `/incidents/{id}/postmortem` | M5 表单保存人工复盘（字段同上）；成功 303 回 `/incidents/{id}/replay?notice=postmortem_saved#postmortem`；无权限 303 `forbidden_role`；校验失败 303 `postmortem_invalid` |
| GET | `/docs`、`/redoc`、`/openapi.json` | FastAPI 文档（公开；业务 API 本身仍受登录保护） |

内部端口（仅 `127.0.0.1`）：`market-query-svc` `:9102`（`/quote`、`/admin/latency`、`/metrics`、`/healthz`）、Prometheus `:9090`、Alertmanager `:9093`。K8s 执行面（k3s，NodePort）：`market-entry`（入口/维护页）`30080` 对公网开放，`market-query-svc` `30002` 仅内网；云上 MySQL/Redis 由 Compose 改绑 `10.0.2.1`（VPC 私网、安全组不放行）。

## 7. 数据模型（M1–M5）

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `incidents` | `incident_no`、`title`、`severity`、`status`、`service`、`source_key`、`acknowledged_at`、`resolved_at`、时间戳 | 一次事故；`incident_no` 与 `source_key` 唯一；`status` 为 `open/acknowledged/resolved` |
| `alerts` | `incident_id`、`fingerprint`、`alertname`、`severity`、`status`、`labels_json`、`annotations_json`、`starts_at`、`ends_at` | 事故下的告警明细；`(incident_id, fingerprint)` 唯一；告警恢复时 `status=resolved`、写 `ends_at` |
| `incident_events` | `incident_id`、`event_type`、`actor`、`message`、`payload_json` | 时间线事件：`incident_created`、`alert_received`、`incident_acknowledged`、`incident_resolved`、`alert_resolved`，M3 增加 `runbook_planned`、`runbook_approval_requested`、`runbook_approval_recorded`、`runbook_approved`、`runbook_rejected`、`runbook_execution_requested`、`runbook_expired`，M4 增加 `runbook_execution_started`、`runbook_execution_succeeded`、`runbook_execution_failed`、`runbook_rollback_started`、`runbook_rollback_succeeded`、`runbook_rollback_failed`、`runbook_execution_rolled_back` |
| `audit_logs` | `incident_id`、`action`、`actor`、`payload_json`、`prev_hash`、`entry_hash`、`created_at` | 全局 hash chain；`entry_hash` 唯一；`incident_id` 可为 NULL（登录/登出/冻结覆盖） |
| `notifications` | `event_key`（唯一）、`event_type`、`incident_id`、`incident_no`、`channel`、`message`、`payload_json`、`created_at` | M2 通知消费者落库；`event_key=event_id` 幂等；`incident_id` FK `ON DELETE SET NULL` |
| `users` | `username`（唯一）、`role`、`display_name`、`password_hash`、`is_active`、时间戳 | M3 业务账号：`requester / approver / admin`；`opsadmin` 环境管理员不写此表；登录/会话解析按 `users` 校验角色与启用状态 |
| `runbook_runs` | `run_no`（唯一）、`incident_id`、`runbook_name/title/version`、`risk`、`destructive`、`break_glass`、`break_glass_reason`、`status`、`snapshot_json`、`snapshot_sha256`、`plan_json`、`created_by/requested_by/approved_at/...`、`approval_expires_at`、`execution_expires_at`、`rejected_by/at/reason`、`execution_requested_by/at/note`、`expired_at`；M4 增加 `execution_started_at`、`execution_finished_at`、`execution_attempts`、`executed_by`、`execution_error`、`verification_passed`、`rollback_reason`、`rolled_back_at` | 处置计划：dry-run 快照 + 审批/执行状态；M4 起记录执行器回写；`incident_id` FK CASCADE |
| `runbook_approvals` | `run_id`、`approver`、`decision`、`note`、`created_at` | M3 审批投票；`UNIQUE(run_id, approver)` 保证一人一票；FK CASCADE |
| `freeze_overrides` | `effective_date`（PK，CST 日期）、`mode`、`note`、`updated_by`、`updated_at` | M3 人工冻结覆盖：`force_frozen` / `force_open`；优先于自动交易时段规则 |
| `runbook_run_steps` | `run_id`、`seq`、`phase`（`step`/`verify`/`rollback`）、`step_id`、`title`、`action`、`target`、`params_json`、`status`、`duration_ms`、`result_json`、`error`、`started_at`、`finished_at` | M4 执行步骤回写：每步成功/失败/跳过、耗时、HTTP 样本与 revision；`UNIQUE(run_id, phase, step_id)`；FK CASCADE |
| `audit_chain_state` | `id`（固定 1）、`last_hash`、`last_id`、`entries`、`updated_at` | M4 链头状态行：`append_audit` 以 `SELECT ... FOR UPDATE` 锁该行串行追加；`verify` 末尾核对 entries/last_hash，被整行删除或截断可发现 |
| `incident_postmortems` | `incident_id`（唯一，FK CASCADE）、`impact_note`、`root_cause`、`response_review`、`action_items`、`owner`、`created_by/at`、`updated_by/at` | M5 人工复盘：一事故一条；空串视为未填（「待补充」）；保存写 `postmortem.updated` 审计 |
| `evidence_exports` | `export_no`（唯一 `EV-YYYYMMDD-<6hex>`）、`incident_id`（FK CASCADE）、`incident_no`、`generated_by/at`、`format`、`file_count`、`bundle_bytes`、`bundle_sha256`、`manifest_sha256`、`manifest_json`、`audit_valid`、`audit_entries`、`audit_broken_at`、`audit_checked_at`、`audit_append_skipped`、`missing_fields_json` | M5 证据导出记录：只增不改（只读审计视角）；`manifest_json` 为规范化 JSON 原文，供离线重算哈希；回放页展示最近 10 条 |
| `schema_migrations` | `version`、`applied_at` | `scripts/migrate.py` 维护的迁移记账表（M2 建，M3 增加 003，M4 增加 004，M5 增加 005） |

DDL 见 [sql/001_init.sql](sql/001_init.sql)、[sql/002_m2_notifications.sql](sql/002_m2_notifications.sql)、[sql/003_m3_runbooks.sql](sql/003_m3_runbooks.sql)、[sql/004_m4_executor.sql](sql/004_m4_executor.sql) 与 [sql/005_m5_postmortem.sql](sql/005_m5_postmortem.sql)；ORM 模型见 [app/models.py](app/models.py)；迁移说明见 [docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md) 第 6 节、[docs/M3-RUNBOOK-APPROVAL.md](docs/M3-RUNBOOK-APPROVAL.md) 第 6 节、[docs/M4-EXECUTOR.md](docs/M4-EXECUTOR.md) 第 9 节与 [docs/M5-REPLAY-POSTMORTEM.md](docs/M5-REPLAY-POSTMORTEM.md) 第 8 节。

## 8. 审计链

- 创世哈希：`0` × 64；
- 每条记录：`entry_hash = SHA256(prev_hash | action | actor | incident_id | canonical_json(payload) | created_at)`；
- `canonical_json` 使用 `sort_keys=True`、无多余空格、保留中文；
- `GET /api/v1/audit/verify` 从头复算，返回首个不一致记录的 `broken_at`；
- 动作：`incident.created`、`incident.acknowledged`、`incident.resolved`、`alert.resolved`、`auth.login`、`auth.logout`、`runbook.planned`、`approval.requested`、`approval.approved`、`approval.rejected`、`runbook.execution_requested`、`runbook.expired`、`config.change_window_override`、`config.change_window_clear`，M4 增加 `runbook.execution_started`、`runbook.execution_succeeded`、`runbook.execution_failed`、`runbook.rollback_started`、`runbook.execution_rolled_back`，M5 增加 `postmortem.updated`（更新复盘，payload 记变更字段与缺失项）、`evidence.exported`（导出证据包，payload 记 export_no、文件数/字节、bundle/manifest 哈希、导出时审计校验结果）；
- 计划/审批的动作记录 `incident_id` 关联到事故；审批快照（`snapshot_json` + `snapshot_sha256`）落在 `runbook_runs`，用于发现「审批后预案被改」；
- **导出时校验与留痕（M5）**：`/evidence` 在生成证据包前重新执行整链校验，把 `audit_valid_at_export`、`audit_broken_at`、校验时 entries/链尾写入 manifest 与 `evidence_exports` 行，随后追加 `evidence.exported` 审计；因此同一份证据包可自证「导出时链是否完整」；链被篡改时仍允许导出（便于取证），但 manifest/页面/导出记录会明确标 `invalid` 并给出 `broken_at`；若链状态行缺失导致无法追加导出审计，导出仍落库并标 `audit_append_skipped=true`；回放、复盘 Markdown、台账与证据读取均为只读，不追加审计；
- 状态流转的「更新事故/告警/计划 + 时间线 + 审计」在同一 DB 事务；MQ 事件在 commit 之后发布（M3 的计划/审批不发布 MQ）；
- **并发安全（M4）**：`append_audit` 先 `SELECT ... FOR UPDATE` 锁 `audit_chain_state` 单行（id=1）再取 `last_hash`/`last_id` 并递增 `entries`，同一事务内完成；MySQL 由行锁串行化，SQLite 由 `BEGIN IMMEDIATE` 串行化；20 并发压测只产生一条不分叉的链（`tests/test_m4_audit.py`）；
- **防截断/防洗白（M4）**：`verify_audit_chain` 末尾核对 `audit_chain_state.entries` 与 `last_hash` 是否与记录一致；若状态行被整行删除但仍有审计记录，`append_audit` 抛 `AuditChainIntegrityError`（拒绝重建链头），`verify` 返回 `valid=false` 并提示状态行缺失；`004` 对历史库回填状态行；
- 仍属「篡改可发现」而非防删库：拥有 DB 超级权限者可同时改记录与状态行，演示/生产应限制 DB 账号与备份。

## 9. 安全与合规

- 本仓库只使用**合成/演示数据**，不接入真实交易、不接入实习单位网络，不使用实习单位任何数据或截图；`market-query-svc` 行情为随机合成；
- `.env` 已被 `.gitignore` 忽略；公网部署前必须修改默认密码与 `WEBHOOK_TOKEN`；Alertmanager token 文件 `deploy/alertmanager/webhook_token` 由脚本派生、600 权限、已 gitignore；
- 多角色登录（M1.5 / M3）：PBKDF2-HMAC-SHA256（600,000 迭代）密码哈希、Redis 服务端会话、`HttpOnly; SameSite=Lax` Cookie、登录/登出写审计链；会话解析时按 `users` 表核对角色与 `is_active`；明文密码不入库、不进 Git；
- 演示/业务账号：明文只写入 `deploy/demo_users.txt`（600 权限、已 gitignore；`--demo` / `m3_prepare.sh` 默认复用固定密码、不轮换，`--rotate` 才轮换；公网演示的固定密码请自行换成不易猜的值，不要复用云主机/仓库/管理员密码）；管理员 `opsadmin` 的密码哈希只放 `.env`；生产/公开演示前应改掉演示账号或删除该文件；
- 操作者身份只取自登录会话；`X-Actor` 请求头被忽略（`smoke_m2.py` 含伪造头测试）；
- 当前公网为 `http://<IP>:8080`，`COOKIE_SECURE=false`；上 HTTPS 后改为 `true`；登录失败尚无速率限制/锁定，长期公网开放前建议在 Nginx 加 `limit_req` 或接入 WAF；
- 网络暴露（M4）：公网只开 **8080**（控制台/健康检查）与 **30080**（K8s `market-entry` 入口与维护页，走 `http://<IP>:30080`）；MySQL/Redis/RabbitMQ/Prometheus/Alertmanager/Compose 版 `market-query-svc` 仍只绑本机回环；云上 MySQL/Redis 通过 `DUTYFLOW_DATA_BIND=10.0.2.1` 仅绑 VPC 私网供 k3s 执行器访问，**安全组不放行 30002/3306/6379/6443/15672/9090/9093**；Prometheus/Alertmanager 无鉴权，严禁暴露公网；
- K8s 最小权限（M4）：`deploy/k8s/10-rbac.yaml` 只给 `dutyflow` 命名空间内的执行器 ServiceAccount 最小 Role（pods get/list；deployments get/patch；replicasets get/list；仅 `market-entry-conf` 的 configmaps get/patch；events list；无 secrets/exec/delete/跨命名空间）；`market-entry` 只读该 ConfigMap；运行期 Secret `dutyflow-runtime` 由 `m4_k8s_prepare.sh` 从 `.env` 生成、不入 Git；维护页内容会公开展示在 30080，文案不要写敏感信息；
- 审计链用于**篡改可发现**，不是防抵赖的法定存证；后续可加签名/外部时间戳；
- 回放/复盘/导出（M5）：回放与复盘 Markdown 只读取已落库的记录，**不会重新执行任何 K8s/Nginx 动作**，也不新增事故事件；复盘写权限仅 `requester/admin`（approver 只读，API 403、表单 303 回只读提示）；证据包含审计 payload、告警载荷、处置备注与人工复盘等敏感材料，导出文件按敏感材料管理（公网演示环境只放合成数据）；`GET /evidence` 有副作用且非幂等（每次导出新增导出记录与 `evidence.exported` 审计），页面导出按钮带二次确认；导出无对象存储、无自动清理，展示最近 10 条；
- 多角色 RBAC 与四眼审批已在 M3 实现，M4 增加执行器 RBAC、异步执行与并发控制（`FOR UPDATE` 行锁 + Redis 运行锁 + 条件 UPDATE，保证同一计划只被执行一次、并发审批两票都计入）；**CSRF token、登录限速/锁定、账号停用 UI 仍未实现**，公开演示时仍建议限制来源或加 Nginx 限流；
- 审计链仅用于篡改可发现，不防内部人删库；演示环境不要使用真实敏感数据。

## 10. 目录结构

```text
dutyflow/
├── app/                      # FastAPI 应用
│   ├── api/                  # health / webhooks / incidents / audit / notifications / runbooks / config / replay（M5：回放/复盘/证据）路由
│   ├── services/             # alert_ingest、incident_actions、users（角色/鉴权）、change_window（冻结窗口）、runbook_workflow（计划/审批/执行请求）、M5 的 replay（回放聚合）、postmortem（人工复盘 + Markdown）、evidence（证据包 + manifest）
│   ├── executors/            # M4 执行器：engine（状态机/验证/自动回滚）、worker、k8s、nginx、nginx_reloader、httpcheck、locks
│   ├── workers/notifier.py   # RabbitMQ 通知消费者（幂等落库 + 模拟值班群）
│   ├── static/               # app.css / app.js / favicon.svg（无外链资源）
│   ├── runbooks.py           # Runbook DSL 模型、加载、校验与动作白名单
│   ├── auth.py               # PBKDF2 密码哈希、密码策略、next 站内校验
│   ├── sessions.py           # Redis / 内存服务端会话
│   ├── messaging.py          # 事件发布与 RabbitMQ 拓扑（Memory/RabbitMQ）
│   ├── webmeta.py            # 操作者/IP/UA 提取、require_role（不信任 X-Actor）
│   ├── audit.py              # 审计 hash chain
│   ├── dedupe.py             # Redis / 内存去重
│   ├── models.py / schemas.py / config.py / db.py / timeutil.py（M5：UTC/CST 双时区）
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
├── scripts/                  # smoke_m1..m5.py / migrate.py / m2_prepare.sh / m3_prepare.sh / m4_k3s_install.sh / m4_k8s_prepare.sh / m2_trigger_latency.py / set_admin_password.py / seed_users.py / validate_runbooks.py / send_test_alert.sh / init_db.py / M6：demo_reset.sh / demo_seed.py / reset_demo.py / backup_mysql.sh / restore_mysql.sh
├── tests/                    # pytest 测试（177 例；M5 回放/复盘/证据 13 例 + M6 演示重置/造数/端到端 23 例）
├── .github/workflows/         # CI：pytest（Python 3.11/3.12，SQLite + memory 后端）+ runbook 校验 + bash -n + py_compile
├── docs/                     # DAY1 / ROADMAP / TECH-STACK / M1.5–M5 各阶段文档 / M4-CLOUD-INCIDENT-REVIEW / M6-DEMO-PLAYBOOK / POSTMORTEM_SAMPLE / portfolio/（一页纸、简历 bullet、面试问答）/ 证据目录
├── docker-compose.yml        # Compose 控制面：9 服务（app/nginx/notifier/数据面/Prometheus/Alertmanager/演示服务）
├── Dockerfile
└── requirements*.txt
```

## 11. 文档

- [docs/DAY1.md](docs/DAY1.md)：Day 1（2026-12-23）云主机采购、启动、验收、排障与回传清单；
- [docs/QA-M1.md](docs/QA-M1.md)：M1/M1.5 复盘问答——昨天真实踩过的坑与处理（采购、安全组、镜像源、GitHub、Nginx 502、登录/界面返工、本地验证）；
- [docs/M1.5-AUTH-UI.md](docs/M1.5-AUTH-UI.md)：单用户登录、鉴权设计、界面重做、本地验收记录、云主机更新与回滚步骤；
- [docs/M2-ALERT-ACTION.md](docs/M2-ALERT-ACTION.md)：真实告警链路、演示服务与规则、状态机、事件总线与通知幂等、迁移、配置、本地验证、云主机部署验收、排障与回滚；
- [docs/M3-RUNBOOK-APPROVAL.md](docs/M3-RUNBOOK-APPROVAL.md)：多角色 RBAC、Runbook DSL 与动作白名单、处置计划状态机、四眼审批、交易时段冻结与 break-glass、数据模型、页面、本地验证、云主机部署验收、排障与已知限制；
- [docs/M4-EXECUTOR.md](docs/M4-EXECUTOR.md)：M4 执行器——混合部署架构、DSL 扩展、异步执行状态机、动作后端与 RBAC、验证失败自动回滚、release 告警、并发与审计链完整性、数据模型、本地验证、云端部署验收与回滚；
- [docs/M4-K3S-INSTALL.md](docs/M4-K3S-INSTALL.md)：云上单节点 k3s 安装、安全组、镜像导入、`m4_k8s_prepare.sh`、排障与卸载；
- [docs/M4-CLOUD-INCIDENT-REVIEW.md](docs/M4-CLOUD-INCIDENT-REVIEW.md)：2026-12-28 M4 上云故障复盘——E1–E11（现象 / 根因 / 修复 / 验证 / 教训）与「如果重来一次」检查清单；
- [docs/evidence/M4-cloud-acceptance.md](docs/evidence/M4-cloud-acceptance.md)：M4 云端验收记录——k3s 执行面、`smoke_m4.py` 10/10、20 张公网重放截图、公网复核、最终状态与遗留；
- [docs/evidence/M5-cloud-acceptance.md](docs/evidence/M5-cloud-acceptance.md)：M5 云端验收记录——`smoke_m5.py` 10/10（事故 14；回放 90 = 59 + 31；JSON `EV-20261229-EAB34A` / ZIP `EV-20261229-4DF870`；entries=247）、13 张公网重放截图、一次真实复盘编辑与审计 +1（259→260 / 34→35）、公网复核、最终状态与遗留；5 个主机证据（`M5-smoke.txt`、`M5-compose.ps.txt`、`M5-app.log`、`M5-healthz.json`、`M5-readyz.json`）已回传归档至 `docs/evidence/`；
- [docs/M5-REPLAY-POSTMORTEM.md](docs/M5-REPLAY-POSTMORTEM.md)：M5 事故回放、人工复盘与证据包——回放五层与双时区、复盘字段与「待补充」、Markdown 8 节、7 文件证据包与 manifest 哈希、导出时整链校验与篡改/状态行缺失处理、页面/播放器/API、迁移 005、本地验证（154 passed + smoke_m5 10 步）、云端部署验收与回滚、排障与已知限制；
- [docs/evidence/M6-cloud-acceptance.md](docs/evidence/M6-cloud-acceptance.md)：M6 云端验收记录——`demo_reset.sh --yes` 第四次成功（A `INC-20261230-2FF4FA` + `EV-20261230-CAB596` ZIP / B `INC-20261230-34A1EE` 0/2 待审批 / C `INC-20261230-8F83A6` 自动回滚 + `EV-20261230-C54768` JSON；审计链 41 条 valid、入口 `v1-good`）、四次造数历程（首跑 A 断言 / 二次 C 入口探测 / 三次云上旧代码 / 四次成功）、8 个主机证据、16 张只读公网重放截图（`docs/evidence/ui/cloud-m6/`）、公网复核、最终状态与遗留；
- [docs/M6-DEMO-PLAYBOOK.md](docs/M6-DEMO-PLAYBOOK.md)：M6 演示收尾包——演示基线 A/B/C、一键重置/造数（`reset_demo.py` + `demo_seed.py` + `demo_reset.sh`）、5–8 分钟分镜与备用讲解点、MySQL 备份/恢复演练（`backup_mysql.sh` / `restore_mysql.sh`）、安全组收紧、云端上线与排障；
- [docs/POSTMORTEM_SAMPLE.md](docs/POSTMORTEM_SAMPLE.md)：真实导出的事故复盘 Markdown 样例（本地事故 `INC-20261225-C746F8`，含连续表格与验证样本）；
- [docs/portfolio/ONE-PAGER.md](docs/portfolio/ONE-PAGER.md)：项目一页纸（一句话、架构、组件分工、差异化对比、关键数字与边界）；
- [docs/portfolio/RESUME-BULLETS.md](docs/portfolio/RESUME-BULLETS.md)：简历 bullet（4 条完整 + 3 条精简）、技能清单与 90 秒开场；
- [docs/portfolio/INTERVIEW-QA.md](docs/portfolio/INTERVIEW-QA.md)：面试 22 问与诚实答法（架构取舍、Redis/审计链/四眼/冻结时区、执行器 RBAC、自动回滚、读视图与 K8s 500 两个真实 bug、回放/复盘/证据包、生产化与不足）；
- [docs/TECH-STACK.md](docs/TECH-STACK.md)：技术栈全景——框架/库/平台/自研四层、9 个容器逐层讲清、登录/告警/Runbook 三条链路串讲、面试问法与学习顺序；
- [docs/ROADMAP.md](docs/ROADMAP.md)：完整目标架构、M1–M6 阶段拆分、验收、风险、技能与展示方式（M6 已完成云端验收）；
- [docs/evidence/](docs/evidence/)：截图、验收输出等证据（M1 起逐步积累）。

## 12. 路线图摘要

| 阶段 | 时间 | 目标 | 核心验收 |
| --- | --- | --- | --- |
| M1 | 12/23–12/24 | 告警→事故→Redis 去重→审计链（已完成云端验收） | `smoke_m1.py` 通过；控制台可见；审计链可验 |
| M1.5 | 12/23 | 单用户登录 + Redis 会话 + 登录/登出审计 + 值班台界面重做（已完成云端验收） | 未登录被拦；登录后可用；旧 Cookie 重放失效；`smoke_m1.py` 10 步通过；15 个测试通过 |
| M2 | 12/23–12/24 | 真实 Alertmanager + 演示服务 + ack/resolve + MQ 通知（已完成云端验收） | 真实告警自动建单；状态流转；告警恢复不自动关单；重复通知只落一条；`smoke_m2.py` 12/12 通过；39 个测试通过 |
| M3 | 12/24–12/25 | Runbook DSL + dry-run + 多角色 RBAC + 四眼审批 + 交易时段冻结（已完成云端验收） | 无审批不能执行；自审批被拒；冻结时段被拒；全程审计；`smoke_m3.py` 14/14；51 个测试通过；云上 12 张截图与审计链 entries=115 |
| M4 | 12/25–12/28 | K8s/Nginx 真实执行器 + RBAC + 回滚 + 审计并发安全（已完成云端验收） | 真实告警→计划→双人审批→执行器回滚/维护页→验证回写；失败自动回滚；并发只执行一次；`smoke_m4.py` 10/10；141 个测试通过；云上 20 张重放截图、audit entries=239；见 [M4 验收](docs/evidence/M4-cloud-acceptance.md) |
| M5 | 1/11–1/25（2026-12-29 提前完成） | 事故回放 + 复盘生成 + 证据导出（已完成云端验收） | 五层回放时间线（UTC/CST 双时区、只读、播放器）；复盘 5 字段 + 待补充 + Markdown 8 节；证据包 7 文件 + manifest 哈希 + 导出时整链校验/篡改可定位；`smoke_m5.py` 10/10 与 13 个 M5 测试；本地 11 张 `m5-*.png`；**云上 `a3e0865`：`smoke_m5.py` 10/10（事故 14；JSON `EV-20261229-EAB34A` / ZIP `EV-20261229-4DF870`）、13 张云端重放截图、audit entries=264；见 [M5 验收](docs/evidence/M5-cloud-acceptance.md)** |
| 缓冲 | 2/8–2/14 | 春节缓冲/收尾 | 只修不扩 |
| M6 | 2/15–2/20（演示收尾包 2026-12-29 就绪；云端验收 2026-12-30 提前完成） | 演示重置/造数、备份恢复、5–8 分钟分镜、作品包、CI、演示视频与简历 | 演示基线一键重建（A 已恢复 / B 待审批 / C 自动回滚）；演示手册与作品包三件套；CI 跑通；**本地验证：177 passed、23 例 M6、`bash -n` 与 WSL 桩测试通过**；**云端验收（2026-12-30，云上 `2809470`）：`demo_reset.sh --yes` 第四次成功、A/B/C 终态 3/1/1/1、审计链 41 条 valid、8 个 `M6-*` 主机证据、16 张只读公网重放截图 `docs/evidence/ui/cloud-m6/`、公网复核通过；见 [M6 验收](docs/evidence/M6-cloud-acceptance.md)**；下一步：演示视频、安全组收紧、`git tag v1.0`、简历定稿 |

### 已知限制（M1–M6）

- **单节点假设**：k3s 单节点、执行器单副本（Deployment `Recreate`，靠 Redis 运行锁 + DB 条件 UPDATE 防重复执行；执行器崩溃时，`execution_requested` 计划会被下一个 worker 领取，`executing/verifying` 计划由 `recover_interrupted_runs` 标为失败并写审计）；应用控制面仍是 Compose 单机，不是 HA；
- 多角色 RBAC、四眼审批与交易时段冻结已实现；但**无 CSRF token、无登录失败限速/锁定、无账号停用 UI**；`/docs` 公开；
- **M4 执行器仍为受控演示范围**：动作白名单只有 4 类（K8s `get_rollout`/`rollout_undo` 仅 `dutyflow/market-query-svc`；Nginx 维护页开关仅 `market-entry-conf`；`http.check` 仅内部地址）；`rollout_undo` 只支持 `to_revision=previous`；验证器只有 `http.check`（状态码 + 耗时阈值 + 重试），无业务指标/日志断言；执行器指标尚未接 Prometheus；维护页经 reloader 每 2s 轮询 ConfigMap 生效；
- 执行器与计划/审批事件暂不发 MQ（仅写审计与时间线，通知仍只覆盖事故建档/确认/恢复）；M4 未做 NetworkPolicy；`deploy/k8s/30-market-query-svc.yaml` 以 `APP_VERSION`/`DEFAULT_LATENCY_MS` 切换版本来模拟发布，非真实镜像升级；
- 故障演练（v3-bad→v4-bad→回滚→维护页→`close-maintenance-page` 恢复）为验收脚本内的受控流程；实验结束后请执行 `kubectl apply -f deploy/k8s/30-market-query-svc.yaml` 复位；
- M3 冻结日历固定（周一至周五 09:15–11:30、13:00–15:00，CST），无法定节假日/临时休市；审批/执行过期为惰性判定；break-glass 为单人事先声明 + 双人审批，无事后复核流；Runbook YAML 启动时加载缓存，改文件需重启 app；账号由 CLI 维护；
- Prometheus/Alertmanager 单实例、无 HA；仅 `HighLatency` 一条真实规则；TSDB 保留 3 天；二者无鉴权、仅绑定 `127.0.0.1`；M4 告警按 `release` 标签分组，每次演示发布用唯一 `release`（如 `v2-bad-<runid>`）避免合并进历史事故；
- 通知为「模拟值班群」：只落库 + 容器日志，不接真实钉钉/飞书/企业微信；无升级/值班表；
- 事件发布为 commit 后 best-effort，无 outbox（极端情况会丢通知，业务与审计不受影响）；消费者单实例，无死信队列；
- 告警恢复不自动关单（有意设计），事故 resolved 后不可重开；无「误报/忽略」分支；
- **M5 适用范围**：回放是「已落库记录的重放」，不重放 MQ 消息、不保存执行时点页面截图、不重新执行动作；治理层（冻结覆盖/复盘/导出）按事故时间窗（建档→恢复或当前）与 `incident_id` 关联归属，跨事故的登录/登出不在事故时间线中（审计层只含 `incident_id` 命中的审计行）；回放/复盘/导出均同步读 MySQL，不做缓存或预计算；复盘不强制全填（缺失显示「待补充」），无审批/会签流程；导出记录页面只展示最近 10 条，无对象存储、无保留策略/清理任务；`GET /evidence` 有副作用且非幂等；证据包不含截图/附件，时间只提供 UTC 与 CST（UTC+8）；回放列表/台账一次最多取最近 60 条事故、400 条导出；
- **M6 演示收尾范围**：`scripts/reset_demo.py` 会不可逆清空 11 张业务表、把审计链状态行重置为 GENESIS、清 Redis `dutyflow:*` 键（所有会话失效）/RabbitMQ 两个队列/演示延迟，**只用于演示/测试环境，绝不能在真实生产数据上运行**；`demo_seed.py` 依赖云主机本地 `docker compose`、`kubectl`、`deploy/demo_users.txt` 与 `.env`，会临时创建 Alertmanager 静默（6 分钟自动过期）并短暂注入 K8s 版本/延迟，造数中的告警是合成 webhook（用于避免依赖真实告警时序），A/C 的真实 K8s 回滚与维护页切换仍走真实执行器；演示数据是脚本在几分钟内生成的合成台账，不是真实业务时间；CI 只覆盖 SQLite + memory 后端的 pytest 与脚本静态检查（MySQL/Redis/RabbitMQ/k3s 真实链路仍靠云端 smoke 与验收）；Grafana/Loki 未做（可选）、无演示视频文件、安全组 SSH 限源与 HTTP 80 收紧待人工执行、`git tag v1.0` 与简历定稿待收尾；`backup_mysql.sh`/`restore_mysql.sh` 为逻辑备份（`mysqldump --single-transaction`），无定时备份/异地容灾，恢复演练需人工在云上执行；
- 未做 Grafana/Loki 看板与日志聚合、真实 IM 通知；M6 的演示基线已在云端验收（云上 `2809470`，A/B/C 就绪、审计 41 条 valid、记录见 [M6 验收](docs/evidence/M6-cloud-acceptance.md)），尚余 5–8 分钟演示视频、安全组 SSH 限源/HTTP 80 收紧、`git tag v1.0` 与简历定稿；本地 3 节点 kubeadm 集群未用于本次验收（M4 按云上单节点 k3s 主路线完成，kubeadm 仅保留为练习）；
- 无域名/HTTPS，先用 `http://<公网IP>:8080`（`COOKIE_SECURE=false`，上 HTTPS 后改 `true`）；
- Docker Compose 已在云主机实际运行并通过 M1、M1.5、M2、M3 验收（M1.5 于 2026-12-23 更新到 `be53fa0`，见 [docs/evidence/M1.5-cloud-acceptance.md](docs/evidence/M1.5-cloud-acceptance.md)；M2 于 2026-12-24 更新到 `442ba72`，见 [docs/evidence/M2-cloud-acceptance.md](docs/evidence/M2-cloud-acceptance.md)；M3 于 2026-12-25 更新到 `931597f`：9 服务、迁移 001–003、多角色审批/冻结/执行请求经用户人工验收与助手 12 步自动化重放通过，12 张云截图见 `docs/evidence/ui/cloud-m3/`，记录见 [docs/evidence/M3-cloud-acceptance.md](docs/evidence/M3-cloud-acceptance.md)）；**M4 于 2026-12-28 在云上完成升级与验收**（云上 `109ac6b`：Compose 9 服务 + 单节点 k3s 执行面（`executor`、`market-entry`、`market-query-svc`）；`m4_k8s_prepare.sh` PASS=16 FAIL=0、`smoke_m4.py` 10/10 `M4 SMOKE PASSED`、用户实操与助手无头 Edge 20 步公网重放通过，20 张云截图见 `docs/evidence/ui/cloud-m4/`，记录见 [docs/evidence/M4-cloud-acceptance.md](docs/evidence/M4-cloud-acceptance.md)；当天 E1–E11 故障与修复见 [docs/M4-CLOUD-INCIDENT-REVIEW.md](docs/M4-CLOUD-INCIDENT-REVIEW.md)；`61adc18` 的登录页/文案已随 M5 上云）。**M5 于 2026-12-29 在云上完成升级与验收**（云上 `a3e0865`：仅重建 `app` + 重启 `nginx` + 迁移 005；`smoke_m5.py` 10/10 `M5 SMOKE PASSED`（事故 14；回放 90 = 59 + 31；JSON `EV-20261229-EAB34A` / ZIP `EV-20261229-4DF870`；audit entries=247）；助手无头 Edge 13 步公网重放（含一次真实复盘编辑，`postmortem.updated` +1；复核 entries=264、整链 valid）通过，13 张云截图见 `docs/evidence/ui/cloud-m5/`，记录见 [docs/evidence/M5-cloud-acceptance.md](docs/evidence/M5-cloud-acceptance.md)；M5 未改 k3s 清单、无新服务/端口/环境变量）。**M6 于 2026-12-30 在云上完成演示基线验收**（云上 `2809470`：仅同步脚本/文档并重跑 `demo_reset.sh --yes`，无 rebuild/迁移；A `INC-20261230-2FF4FA` / B `INC-20261230-34A1EE` / C `INC-20261230-8F83A6`，审计链 41 条 valid；8 个 `M6-*` 主机证据与 16 张只读公网重放截图 `docs/evidence/ui/cloud-m6/`，记录见 [docs/evidence/M6-cloud-acceptance.md](docs/evidence/M6-cloud-acceptance.md)；备份 `/opt/dutyflow-backup/dutyflow-m6-demo-20261230-103014.sql`）。
