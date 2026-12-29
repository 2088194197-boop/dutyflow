# 面试 20+ 问与答法（DutyFlow）

> 用法：先背「一句话」和「数字」，再用自己的话讲机制；答不上来的细节**直接承认 + 说你会怎么查**，不要编。每题末尾的「追问」是面试官最可能深挖的方向。
> 相关代码/文档都在仓库：<https://github.com/2088194197-boop/dutyflow>；证据在 `docs/evidence/`。

---

## Q0. 用 1–2 分钟介绍这个项目

**答**：DutyFlow 是一个面向金融值班的可执行 Runbook 与应急审计平台。它解决三件事：告警重复建单、处置动作不可控、事后无法自证。链路是：Prometheus/Alertmanager 真实告警 → webhook 建单 + Redis 指纹去重 → 值班员 ack → 选 Runbook 生成 dry-run 快照 → 两人四眼审批（交易时段破坏性计划默认冻结）→ k3s 里的执行器执行 K8s/Nginx 动作并做 HTTP 验证 → 验证失败自动回滚止损 → 全过程写 SHA-256 审计链 → 事后五层回放、人工复盘、导出带 manifest 哈希的证据包。
**追问**：你负责哪部分？→ 个人项目，从设计、编码、测试、部署到云端验收都是我自己做；AI 辅助编码，但每个结论都落在测试和验收证据上。

## Q1. 为什么做这个方向？和常见练手项目有什么不同？

**答**：常见练手是「工单系统 / 告警看板 / 博客 + Redis 缓存」，做完只能证明会用框架。我想做一个和值班真实痛点对齐、又能把 Redis/MySQL/Nginx/K8s/Docker 全用上的项目：告警去重需要 Redis；事故/审批/审计需要 MySQL 事务；四眼审批与执行需要 K8s RBAC + 真实动作；回放/复盘/证据包是金融合规场景下「事后可证明」的刚需。所以它不像 PagerDuty（偏通知），也不像 Rundeck/Ansible（有执行但没有事故档案、四眼审批、冻结窗口与审计链）。

## Q2. 为什么是 Compose 控制面 + k3s 执行面，而不是全上 K8s？

**答**：权衡了时间、资源与风险。控制面（MySQL/Redis/RabbitMQ/app/notifier/nginx/Prometheus/Alertmanager）用 Compose 编排，稳定、排障简单、和已有数据卷兼容；执行面才需要 K8s API（Deployment、rollout undo、ConfigMap、RBAC），所以把行情服务、Nginx 入口、执行器放进单节点 k3s。4C8G 单机资源有限，全上 K8s 会把时间耗在存储/Ingress/镜像上，而不是核心链路。**这也是一个可回退设计**：M4 之前控制面已经验收，k3s 独立上线，出问题可回退到 Compose 版本。
**追问**：生产会怎么改？→ 控制面也上 K8s（StatefulSet/Operator 或托管 MySQL/Redis），执行器按命名空间/集群拆分，把「执行面」做成多集群 agent；但审计链仍要保持单写序列或分区顺序。

## Q3. 架构里每个组件具体做什么？

**答**：MySQL 是唯一事实来源，存事故、告警、事件、Runbook 计划/审批/步骤、复盘、导出、用户、审计和 `audit_chain_state`；Redis 做告警指纹去重（300s）、会话（服务端存储，登出即失效）、执行器分布式锁；RabbitMQ 做事件总线，`dutyflow.events` 由 notifier 幂等消费落 `notifications`；Nginx 是 8080 控制台入口（反代 + 安全头 + 静态资源），k3s 内的 Nginx 是 30080 行情入口（ConfigMap 控制 normal/maintenance 热加载）；Docker/Compose 管控制面；k3s 跑行情服务、入口、执行器；Prometheus+Alertmanager 产生真实告警。

## Q4. Redis 具体怎么用？告警去重 key 怎么设计？

**答**：三种用途：① 去重：webhook 按 `groupKey` 算 `source_key=sha256(groupKey)`，Redis key `dutyflow:alertgroup:<source_key>` 带 300s TTL；命中就合并到同一事故（追加 alert、更新事件、写审计），不新建。② 会话：`dutyflow:session:<sid>` 存 `[username, password_fingerprint]`，密码改了指纹变化会话自动失效；Cookie 是 HttpOnly + SameSite=Lax + Path=/，默认 12h。③ 执行器锁：`dutyflow:executor:lock:<run_id>` 防止多执行器/多副本重复领取。
**追问**：Redis 挂了怎么办？→ 测试用 memory 后端；生产去重可降级到 MySQL 唯一约束/短窗口，会话降级需重新登录；当前演示环境 Redis 是单点，这是已知边界。为什么 300s？→ 与告警分组窗口和值班确认节奏对齐；TTL 太长会把不同时段告警合并，太短会重复建单。

## Q5. 审计链怎么防篡改？为什么不用区块链？

**答**：每条审计的 `entry_hash = sha256(prev_hash|action|actor|incident_id|canonical_json(payload)|created_at)`，`prev_hash` 是上一条的 hash，创世是 64 个 0；`audit_chain_state` 单行记录 `last_hash/last_id/entries`。校验时逐条复算并核对状态行；状态行缺失会拒绝重建（`AuditChainIntegrityError`），防止「删掉状态行重算整链洗白」。不用区块链：单系统内只需要「防误改/可定位/可复算」，单行锁 + 哈希链 + 事务成本远低于链，也不需要共识；真要防内部 DBA 篡改，可以把链尾 hash 定期外发/签名锚定，这是可扩展方向。
**追问**：能防删除最后一条吗？→ 删尾会导致 `entries`/`last_hash` 与记录不一致，verify 报「状态与记录不一致」；测试覆盖删尾。能防改 payload 吗？→ 改 payload 复算 entry_hash 不匹配，`broken_at` 指向该条。

## Q6. 并发写审计/审批/执行怎么保证正确？

**答**：三点：① 审计：`append_audit` 在事务里 `SELECT ... FOR UPDATE` 锁 `audit_chain_state` 单行，按序更新 last_hash/entries；MySQL 行锁把并发追加串行化，测试用 20 线程并发验证无断链。② 审批：同一 `(run_id, approver)` 唯一边界 + 行锁读取 run；重复投票/自审返回 409/403；两个审批人同时投票都计入（不会丢票）。③ 执行：先 Redis 锁，再条件 UPDATE `approved → executing`（只有状态匹配才成功）；两个并发 execute 请求一个 200、一个 409（smoke_m4 实测 `[200, 409]`）。

## Q7. 四眼审批状态机怎么设计？

**答**：`planned → pending_approval → approved | rejected | expired → execution_requested → executing → succeeded | rolled_back | failed`。规则：quorum=2；发起人不能自审（403）；同一审批人只能一票（409）；每票记通过/驳回与意见；审批窗口 30 分钟、通过后执行窗口 30 分钟，过期惰性判定为 expired 并写审计/时间线；驳回则终止。审批与执行都写审计（`approval.requested/approved/rejected`、`runbook.execution_requested/started/succeeded/rolled_back/failed`）与时间线。
**追问**：为什么要 30 分钟窗口？→ 防止「批了但很久以后被悄悄执行」；过期后要重新走审批。

## Q8. 交易时段冻结与 break-glass 怎么做的？时区怎么处理？

**答**：冻结规则按 **Asia/Shanghai（CST）**：周一至周五 09:15–11:30、13:00–15:00 为交易时段，破坏性（destructive）计划默认冻结；管理员可以按日期设置 `force_open`/`force_frozen` 覆盖（写审计 `config.change_window_override/clear`），并优先于时段判断。值班员提交或审批紧急破坏性计划时，如果已冻结，必须写 `break-glass` 原因才允许继续，原因写入审批/审计。所有时间在库里存 naive UTC，展示同时给 UTC 与 CST（回放/复盘/证据包双时间）。
**追问**：节假日？→ 当前按周一至周五 + 交易日判断（周末/非交易日不冻结）；A 股法定节假日表未内置，属已知限制，生产可以接交易日历。

## Q9. 执行器怎么保证只做允许的事？RBAC 怎么配？

**答**：执行器是 k3s 里的 Deployment（`executor`），用独立 ServiceAccount `dutyflow-executor` + **命名空间级 Role**（不用 ClusterRole）：`apps/deployments` get/patch、`apps/replicasets` get/list、`core/pods` get/list、`core/events` list、`core/configmaps` 仅 `resourceNames: [market-entry-conf]` 的 get/patch；**不授予** secrets、pods/exec、pods/log、delete，也不给其他 ConfigMap 与跨命名空间权限。`market-entry` 的 reloader 用另一个 SA，只读 `market-entry-conf`。Smoke 用 `kubectl auth can-i` 验证 9–10 条 allow/deny（如 secrets no、其他 ConfigMap no、跨命名空间 no、pods/exec no）。动作本身也走白名单（`k8s.get_rollout`、`k8s.rollout_undo`、`nginx.enable_maintenance/disable`、`http.check`），步骤在审批时固化成 SHA-256 快照，执行器只按快照执行。可进一步收紧：deployment patch 目前是命名空间级，可以用 `resourceNames` 限定到 `market-query-svc`（当前靠动作白名单 + 目标校验约束）。

## Q10. 验证失败自动回滚怎么实现？回滚也失败怎么办？

**答**：Runbook YAML 里每份预案有一个 `verify` 列表和 `rollback` 步骤（如 `nginx.enable_maintenance`）。执行器按 `step → verify` 顺序执行；每个 `http.check` 带 `expect_status/max_duration_ms/attempts/interval_ms`，记录每次尝试样本；任何 verify 失败 → 执行 rollback 步骤 → 终态 `rolled_back`（`verification_passed=false`，写 `rollback_reason`，如「响应耗时 1500ms 超过阈值 800ms（共尝试 3 次）」）；如果回滚也失败或没有 rollback 步骤 → `failed`，需人工介入。演练里 v3-bad→v4-bad 的回滚目标仍是坏版本，所以验证超时后自动开维护页 503 止损；后续 close-maintenance 计划恢复入口。
**追问**：回滚之后事故会自动关吗？→ 不会；回滚/恢复只写执行结果与时间线，事故状态仍需值班员确认 resolve（告警恢复也不自动关单）。

## Q11. 长驻 worker 的「执行请求一直待执行」是怎么发现和修的？

**答**：这是 M4 上云最典型的问题。现象：execute 后 run 停在 `execution_requested`，页面一直「待执行」，worker 只有启动日志、没有报错。排查：`docker compose exec` 进 MySQL 看 `information_schema.innodb_trx`，发现 worker 的 Session 从启动起一直有 RUNNING 事务（`trx_started` 是启动时刻）；MySQL 默认 REPEATABLE READ 下长事务的读视图冻结，看不到新提交的请求。修复：worker 空闲路径 `db.rollback()`（`_claim_next` 无候选/锁异常/循环后、`run_once` 空结果），并将非 SQLite 连接隔离级别设为 `READ COMMITTED`；加了 6 个回归测试；云端日志出现 `expired 1 stale execution request(s)` 且后续请求正常领取。**教训**：长驻进程复用 Session 必须管理事务边界；SQLite 与 MySQL 行为不同，测试通过不代表云上通过。

## Q12. K8s 回滚 500 那个 bug 怎么定位的？

**答**：云端 smoke 报「回滚失败：K8s api_error: 回滚 Deployment dutyflow/market-query-svc 失败：500 Internal Server Error」，但不知道 500 的具体原因（旧 `_api_error` 只拿 `exc.status`）。修复两步：① 错误详情：解析 `ApiException.body` 里的 `Status.message` 拼到错误里；② 根因：`_to_dict()` 直接调 K8s 模型 `to_dict()`，输出 snake_case 和 null 字段（如 `container_port`、`readiness_probe`），strategic-merge-patch 把未知字段拒绝导致 API server 500；改用 `ApiClient().sanitize_for_serialization`（camelCase、忽略 None），回退才用 `to_dict()`。加 5 个真实模型/错误详情的测试。**教训**：先把服务端错误信息透出，再猜根因；K8s 客户端两种序列化语义不同。

## Q13. 回放、复盘、证据包分别怎么设计？为什么回放不重新执行？

**答**：回放是只读聚合：把事故事件、每份计划的审批与执行步骤（含验证样本）、治理动作（冻结覆盖、复盘更新、导出）、审计哈希明细，按 UTC+层序排成五层时间线（事件/审批/执行/治理/审计）；默认「全部」= 前四层叙事，避免哈希淹没故事；审计层单独看；不触发任何 K8s/Nginx 动作、不追加审计，所以可重复、可作证据。复盘：自动生成事实（摘要、影响、时间线、处置、验证证据、审计、导出记录），人工填 5 个字段（影响补充/根因/处置复盘/改进项/负责人），缺项显式标「待补充」，不编造；保存写 `postmortem.updated` 审计。证据包：导出时**重新整链校验**，生成 7 个文件（incident/timeline/runs/audit_incident/audit_chain/audit_verify/postmortem.md）+ manifest（逐文件 SHA-256、bytes、bundle_sha256、manifest_sha256、audit_valid_at_export、broken_at、missing_fields），写 `evidence_exports` 并追加 `evidence.exported` 审计；ZIP 里含 manifest.json。篡改后导出会 `audit_valid=false` 并给 `broken_at`；状态行缺失时 `audit_append_skipped=true` 仍导出。

## Q14. 告警去重与事故状态机：为什么告警恢复不自动关单？resolved-only webhook 为什么忽略？

**答**：同一个 `groupKey`（`source_key`）无论历史事故状态都合并进旧事故，不新建（要新建必须换 groupKey，这是重要语义）。告警恢复（Alertmanager 的 `resolved`）只更新告警状态、写 `alert_resolved` 事件与 `alert.resolved` 审计，不自动把事故 resolve——因为「告警恢复」不等于「业务确认恢复」，值班员要确认处置与验证结果后再关单。resolved-only（没有 firing）的 webhook **不单独建档**：按 groupKey/指纹回溯已有事故，找到就更新告警，找不到就返回「告警已恢复，但未找到匹配的事故记录；resolved 通知不单独建档」，并保持幂等（重复 resolved 不重复记账）。

## Q15. RabbitMQ 通知怎么保证幂等？消息失败/重复怎么办？

**答**：事件表有 `event_key` 唯一约束，notifier 消费时幂等落 `notifications`（重复消息不重复创建通知）；bad message 不会把消费者搞崩（捕获并记录）；发布失败不影响主业务事务（通知是最终一致，不是强依赖）。值班群通知是「模拟」的：把事件渲染成文案写入 `notifications` 表并在页面/日志可见，没有接真实 IM（不引入外部依赖）。

## Q16. 登录、会话与 Web 安全怎么做的？

**答**：单用户入口 + 角色（值班员/审批人/管理员）由管理员通过 `seed_users.py` 创建，无注册/找回；密码 PBKDF2-HMAC-SHA256 600,000 次；会话存 Redis，HttpOnly + SameSite=Lax（+ 生产可加 Secure），登出/改密失效；未登录页面 303 到 `/login?next=`（站内校验），API 401；登录/登出/越权/关键动作写审计；CSP 只允许 self、`X-Frame-Options: DENY`、`nosniff`、`Referrer-Policy`、`Cache-Control: no-store`；表单同源 + 会话校验（跨站表单无法携带有效会话）；XSS 依赖 Jinja2 自动转义 + 无内联脚本（CSP）；密码错误通用提示不泄露账号是否存在。
**追问**：能防暴力破解吗？→ 演示版没做限流/锁定（已知限制）；生产会加 Nginx `limit_req`、失败计数锁定、MFA。

## Q17. Nginx 在项目里的角色？维护页怎么切？502 为什么发生？

**答**：8080 的 Nginx 反代 app 并做安全头/静态资源，是控制台唯一公网入口；k3s 里的 `market-entry` 是行情入口（NodePort 30080），Nginx 根据 ConfigMap `market-entry-conf` 的 `mode=normal|maintenance` 决定转发 upstream 还是返回 503 维护页；`reloader` sidecar 监听 ConfigMap 变化并 reload。维护页由执行器的 `nginx.enable_maintenance/disable` 动作 patch ConfigMap + 等 reloader 生效。502 的教训：app 容器重建后 IP 变化，Nginx 仍缓存旧 upstream IP，所以每次重建 app 后都要 `docker compose restart nginx`（M1 踩过，已写进 README/部署步骤）。

## Q18. 怎么测试的？173 个测试和 smoke 怎么分工？

**答**：pytest（SQLite + 内存后端 + fake 执行器）覆盖业务逻辑与边界：状态机、权限、审批并发/过期、冻结窗口、DSL 校验、执行器步骤/回滚/失败、审计链并发/篡改/删尾、回放分层/双时区、复盘权限/待补充/幂等、证据 manifest/zip/篡改、登录/CSRF/安全头等；不需要云上服务，CI 可直接跑。smoke_m1–m5 是**云端真实端到端**（stdlib，无第三方依赖，Python 3.9 兼容）：真实登录、webhook、真实告警、k3s 注入与 rollout、Nginx 503、真实证据导出，每步校验并清理/复位；M4 还自动验证 RBAC 与并发 execute。另外脚本用 WSL 桩测试（假 docker/curl）验证 backup/restore/demo_reset 的流程与拒绝路径。
**追问**：测试比例/覆盖率？→ 没统计覆盖率；重点在状态机、并发、审计链、证据哈希等高风险路径；UI 用无头 Edge 截图 + console error/request 检查（11 张本地 + 13 张云端）。

## Q19. 上云过程中最难的问题？怎么排查的？

**答**：三件事。① worker 读视图冻结（见 Q11），靠 `information_schema.innodb_trx` + 时间戳对上启动时刻定位。② K8s patch 500（见 Q12），先补错误详情再定位序列化。③ 部署链路里的「假成功」：`git fetch` 报错后 `merge` 仍显示 Already up to date（HEAD 没变），以及 Edge 缓存旧 30080 页面导致截图还是 503——之后养成习惯：任何同步/构建/截图后都**核对版本指纹**（`git log -1`、页面 CSS 版本、`?v=` 缓存穿透、`docker compose ps` 镜像/启动时间）。完整的 11 个错误复盘见 `docs/M4-CLOUD-INCIDENT-REVIEW.md`。

## Q20. 如果上生产或规模扩大，你会怎么改？

**答**：分几层：① 高可用：MySQL 主从/托管、Redis Sentinel/Cluster、RabbitMQ 集群、控制面多副本；执行器按集群部署并用心跳/租约，避免单点；② 审计链：单写序列会成瓶颈，可按事故分片或采用「分段链 + 周期签名/外发锚定」；③ 执行器：动作插件化、审批与执行分离（独立签名、双人复核执行令牌）、支持回滚也失败的人工接管流程；④ 安全：限流/WAF、MFA、密钥托管（KMS/Vault）、最小权限与审计；⑤ 可观测：Grafana/Loki、执行器指标、审计链校验定时任务；⑥ 业务：接交易日历、真实 IM（企微/钉钉）通知、多租户/多团队。

## Q21. 这个项目最大的不足是什么？如果重做会怎么改？

**答**：① 单机环境，HA 与容量没验证；② 执行器动作集有限，是「特定场景自动化」而非通用平台；③ 复盘仍是「系统事实 + 人工填写」，没有做根因推荐/AI 辅助；④ 审批只有 2 人 quorum，未支持会签/转交/代理；⑤ 前端刻意无框架，交互复杂后再扩展成本高；⑥ 演示环境安全加固（限流/MFA）未做。如果重做：更早引入契约测试与真实环境 smoke（而不是只靠单测）、把审计链与证据格式先定 schema 再写实现、更早做 CI。

## Q22. 这个项目你最大的收获是什么？

**答**：三点。① **证据优先**：以前排障靠「应该是」，现在会先找可证事实（事务列表、日志、版本指纹、traceback、复算哈希）再下结论；② **事务边界与并发**是运维开发的硬功夫：MySQL 隔离级别、行锁、唯一约束、Redis 锁/幂等，任何一个想当然都会在真实流量下暴露；③ **把「人」写进系统**：四眼审批、冻结窗口、break-glass、缺项标「待补充」——运维工具的价值不只是自动执行，还要约束和留痕。

## 附：不会的问题怎么答（诚实模板）

「这个我在项目里没做到/没验证过。我的理解是……（说边界），如果要做得先查……（说思路：官方文档/最小复现/压测/看日志），我不会在没验证前下结论。」

*最后更新：2026-12-29。*