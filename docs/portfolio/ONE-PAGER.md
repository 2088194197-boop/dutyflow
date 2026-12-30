# DutyFlow 一页纸（项目作品集）

> 面向金融值班的**可执行 Runbook 与应急审计平台**：把告警→事故→四眼审批→K8s/Nginx 执行与验证→自动回滚→回放→复盘→证据包做成一条可验证的闭环。
> 仓库：<https://github.com/2088194197-boop/dutyflow> · 在线演示：<http://47.106.37.90:8080>（单用户演示环境，账号密码不公开；演示入口 `:30080` 为只读行情服务）

---

## 1. 一句话

**DutyFlow 是一个「做了就要留下证据」的运维应急平台**：告警自动建档并去重，处置动作必须走 Runbook + 四眼审批 + 交易时段冻结，由执行器在 k3s/Nginx 上真实执行并验证；验证失败自动回滚；全过程写入一条 SHA-256 审计链，可回放、可复盘、可导出带 manifest 哈希的证据包。

## 2. 要解决的运维实际问题

金融/交易类系统的值班有三类高频痛点：

1. **告警风暴与重复建单**：同一组告警反复触发，值班群刷屏、事故台账重复；
2. **处置动作不可控**：「谁在什么时候、按哪份预案、对哪个 Deployment 做了什么、验证了没有」散落在聊天记录与手工命令里；交易时段变更尤其敏感；
3. **事后无法自证**：复盘靠回忆拼时间线，无法证明记录未被改写；审计/合规要证据时只能截图。

DutyFlow 把这三件事做成系统能力：指纹去重 + 状态机；Runbook DSL + 四眼审批 + 冻结窗口 + 执行器验证/回滚；五层回放 + 人工复盘 + 可校验证据包。

## 3. 架构（Compose 控制面 + k3s 执行面）

```text
                        公网 47.106.37.90
                 ┌───────────────┴────────────────┐
             :8080 控制台                    :30080 行情入口
                 │                                │
          ┌──────▼───────┐                ┌───────▼────────┐
          │  nginx (Compose) │                │ market-entry (k3s) │ nginx+reloader+ConfigMap
          └──────┬───────┘                └───────┬────────┘
                 │ FastAPI app / UI               │ upstream
   ┌─────────────┼───────────────┐          ┌─────▼─────────────┐
   │             │               │          │ market-query-svc  │ (k3s Deployment)
 ┌─▼───┐     ┌───▼───┐      ┌────▼────┐     │ 合成行情服务 9102  │
 │MySQL│     │ Redis │      │ RabbitMQ│     └───────────────────┘
 │事实 │     │去重/会话│     │事件总线 │
 │+审计│     │+执行锁 │      │通知幂等 │
 └─────┘     └───────┘      └─────────┘
                 ▲
          ┌──────┴──────────────┐
          │ executor (k3s)      │ 最小 RBAC ServiceAccount + Secret
          │ 消费执行请求 → 步骤  │ kubectl rollout undo / patch ConfigMap / HTTP 校验
          └─────────────────────┘

观测：Prometheus（抓 app/Compose 行情服务/k3s 行情服务）+ Alertmanager（真实 HighLatency 告警 → webhook）
执行器：k3s 单节点（v1.37.4）跑 market-query-svc / market-entry / executor；其余 9 个服务在 Docker Compose（阿里云 ECS 4C8G Rocky 9.8，60G ESSD）
```

## 4. 组件分工（都真实用到）

| 组件 | 在系统里的职责 |
| --- | --- |
| **MySQL 8** | 唯一事实来源：事故/告警/事件、Runbook 计划/审批/步骤、复盘、导出记录、用户、审计记录与审计链状态行（`audit_chain_state` 单行锁）。 |
| **Redis 7** | 告警指纹去重（`dutyflow:alertgroup:*`，300s 窗口）、服务端会话（`dutyflow:session:*`，登出/改密失效）、执行器分布式锁（`dutyflow:executor:lock:*`）。 |
| **RabbitMQ** | 事件总线与通知：`dutyflow.events` → notifier 幂等消费落 `notifications`（模拟值班群通知，`event_key` 唯一）。 |
| **Nginx** | 控制台入口（反向代理 app、静态资源、安全头、维护页入口）；k3s 内的 Nginx 作为行情入口，ConfigMap 控制 normal/maintenance 模式并热加载。 |
| **Kubernetes（k3s）** | 执行面：行情服务 Deployment、入口 Nginx+reloader、执行器；执行器用最小 RBAC 只允许指定 Deployment patch、指定 ConfigMap patch、限命名空间 pod 操作，并执行真实 `rollout undo` / ConfigMap patch。 |
| **Docker / Compose** | 控制面编排（mysql/redis/rabbitmq/app/notifier/nginx/prometheus/alertmanager/演示版行情服务），与 k3s 通过私网 `10.0.2.1` 访问 MySQL/Redis。 |
| **Prometheus + Alertmanager** | 真实告警源：记录规则 `HighLatency`（P99>800ms 持续 15s）→ Alertmanager 分组经 webhook 推送建单；告警恢复只更新告警状态，不自动关单。 |

## 5. 亮点与差异化（对比常见练手项目）

| 常见同类 | DutyFlow 的不同 |
| --- | --- |
| 工单系统 / 告警看板 | 不只「记录工单」，而是把审批、执行、验证、回滚、复盘、证据包串成闭环，且执行是**真 K8s/Nginx 动作**。 |
| PagerDuty / 值班通知 | 通知只是其中一环（RabbitMQ 幂等）；核心是 Runbook 审批与可验证执行。 |
| Rundeck / Ansible / 脚本平台 | 有任务执行，但缺事故档案、四眼审批、交易时段冻结、SHA-256 审计链与证据包；DutyFlow 执行前必须过审批与 dry-run 快照。 |
| Chaos 演练平台 | 本项目不主动注入故障；故障由演示服务延迟注入触发真实告警，重点是**处置与证据**。 |
| AIOps 智能分析 | 不做模型预测；聚焦金融值班的**可执行与可审计**，规则确定、可复算。 |
| 区块链存证 Demo | 不引入链；用 `audit_chain_state` 单行锁 + 事务内哈希链 + 导出时整链复算，解决并发追加与防篡改，成本低、可落地。 |

**本项目的创作点**：

1. **Runbook DSL + 四眼审批 + 交易时段冻结 + break-glass**：4 份真实预案（只读排查 / 打维护页 / 回滚 / 关闭维护页），前置条件、dry-run 快照 SHA-256、审批/执行 30 分钟窗口、发起人不能自审、自审/重复投票 409；交易时段（CST 09:15–11:30 / 13:00–15:00）破坏性计划默认冻结，管理员可按日覆盖并留审计。
2. **验证失败自动回滚**：执行器逐步执行并做 HTTP 验证（阈值 800ms、3 次尝试）；验证不过自动执行 rollback 步骤（打开 Nginx 维护页止损），并记录回滚原因。
3. **并发安全的审计链**：事务内单行锁 + 条件更新 + 逐条复算；导出证据包时重新校验整链，篡改/状态行缺失能定位 `broken_at` 或标记 `audit_append_skipped`。
4. **五层回放 + 人工复盘 + 证据包**：回放是**记录重放，不是重新执行**；复盘自动事实 + 人工字段，缺项标「待补充」；证据包 7 文件 + manifest（逐文件 SHA-256 / bundle 摘要 / audit 校验时间），ZIP 可下载。

## 6. 数字与验收（2026-12-25 至 2026-12-30 云端实测）

- **M1–M6 七个阶段**（含 M1.5）全部完成并在阿里云 ECS 验收（M1 告警建档/审计链、M1.5 登录/界面、M2 真实告警+ack/resolve+RabbitMQ 通知、M3 DSL/四眼/冻结、M4 k3s/Nginx 执行/自动回滚、M5 回放/复盘/证据包、M6 演示基线与收尾包）。M6 于 2026-12-30 在云上完成验收：`demo_reset.sh --yes` 第四次成功，重建 A 已恢复 / B 0/2 待审批 / C 自动回滚+恢复三个事故（`INC-20261230-2FF4FA` / `34A1EE` / `8F83A6`，审计链 41 条 valid，入口 `v1-good`）；8 个主机证据与 16 张只读公网重放截图已归档。尚余 5–8 分钟演示视频、安全组收紧、`git tag v1.0` 与简历定稿。
- **自动化测试 177 passed**（SQLite + 内存后端，CI 可跑）；`smoke_m1`(10 步)/`smoke_m2`(12 步)/`smoke_m3`(14 步)/`smoke_m4`(10 步)/`smoke_m5`(10 步) 全部在云端通过。
- **云端真实演练**：真实事故 INC-20261228-5F1753 回滚成功（rev 14→15）；故障演练 INC-20261228-8FD3C6 自动回滚止损（响应 1503ms 超 800ms 阈值、3 次尝试），维护入口 503，随后 close 计划恢复 200；事故 14 回放 96 条（叙事 62 + 审计 34），审计链 265 条 `valid=true`。
- **证据**：`docs/evidence/` 下 M1–M6 云端验收记录、`M5-*`/`M6-*` 主机证据、11 张本地 `m5-*.png` + 13 张云端 `cloud-m5/*.png`（真实事故 14 的逐步回放、复盘保存 +1 审计、证据包导出、只读边界、移动端）+ 16 张云端 `cloud-m6/*.png`（M6 演示基线：控制台 3/1/1/1、审批队列 `[1,0,0,3]`、A/B/C 三事故、回放步进/审计层、A 复盘与 ZIP、C 只读复盘与 JSON、移动端）。
- **工程规模**：FastAPI + SQLAlchemy + Jinja2 原生前端（无框架），约 3 万行代码/脚本（Python 约 1.7 万行，含测试）；4 份 Runbook YAML；5 个 SQL 迁移（001–005）；全部在 4C8G 单机 ECS 上跑通（预算约 ¥180/年）。

## 7. 三件最值得讲的工程问题（面试主打）

1. **长驻 worker 的空闲读事务冻结读视图**：MySQL 默认 REPEATABLE READ 下，worker 复用 Session 导致事务一直不结束，看不到新提交的执行请求（run 永远「待执行」）。修复：空闲路径 `rollback()` + 非 SQLite 连接设 `READ COMMITTED`，并加回归测试；云端日志 `expired 1 stale execution request(s)` 验证生效。
2. **K8s Python 客户端模型序列化**：`to_dict()` 输出 snake_case + null 字段，被 strategic-merge-patch 当 unknown field 拒绝（API server 500）。修复：优先 `ApiClient().sanitize_for_serialization` 转 camelCase 并忽略 None，同时把 `ApiException.body` 的 `Status.message` 透出到错误详情；加 5 个真实模型测试。
3. **审计链并发与防洗白**：多请求并发 append 用 `audit_chain_state` 单行 `FOR UPDATE` + 条件更新；删除状态行重算/重建被拒绝（`AuditChainIntegrityError`）；M4 迁移回填历史状态行；导出时整链复算并写 `audit_valid_at_export`。测试覆盖 20 线程并发、删尾、状态行不一致、payload 篡改。

## 8. 边界与诚实说明

- 单节点 k3s、单机 Compose，定位是「可演示、可审计的应急闭环」，不是生产级高可用；执行器只支持白名单动作（K8s rollout undo、Nginx ConfigMap、HTTP 校验），不是通用远程执行。
- 公网入口做了登录 + 会话 + CSP/安全头 + 安全组最小开放，但未做限流/验证码；演示账号密码只放服务器与本机，不进仓库。
- 回放只读、不重放动作；导出非幂等（每次导出追加 `evidence.exported` 审计）；证据包含敏感操作记录，不能公开上传。
- 演示数据由 `scripts/demo_reset.sh --yes` 一键重置为 3 个事故基线（A 已恢复 / B 待审批 / C 自动回滚恢复），见 [M6 演示手册](../M6-DEMO-PLAYBOOK.md)。

## 9. 60 秒口播版

「我做了一个面向金融值班的应急平台 DutyFlow。它把告警到事故、四眼审批、K8s/Nginx 执行验证、自动回滚、回放复盘、证据包做成闭环，全程写入一条 SHA-256 审计链。架构是 Compose 控制面 + k3s 执行面：MySQL 存事实与审计，Redis 做去重/会话/锁，RabbitMQ 做通知，Prometheus+Alertmanager 产生真实告警。最能体现价值的是验证失败自动回滚：演练里回滚后 /quote 仍 1500ms 超 800ms 阈值，执行器自动打开 Nginx 维护页止损并记录原因；之后可回放 96 条时间线、人工补复盘、导出带 manifest 哈希的证据包。项目 177 个测试，M1–M6 都在阿里云 4C8G 上验收；演示前一键重置就能得到三个事故基线：一个已恢复、一个待审批、一个自动回滚后恢复，还带 16 张公网验收截图和一份云端验收记录。」

## 10. 索引

- 仓库：<https://github.com/2088194197-boop/dutyflow>
- 架构与运维：[README](../../README.md) · [TECH-STACK](../TECH-STACK.md) · [ROADMAP](../ROADMAP.md)
- 里程碑：[M4 执行器](../M4-EXECUTOR.md) · [M5 回放/复盘/证据包](../M5-REPLAY-POSTMORTEM.md) · [M6 演示手册](../M6-DEMO-PLAYBOOK.md)
- 云端验收：[M6 云端验收](../evidence/M6-cloud-acceptance.md) · [M5 云端验收](../evidence/M5-cloud-acceptance.md) · [M4 云端验收](../evidence/M4-cloud-acceptance.md) · [M4 上云故障复盘](../M4-CLOUD-INCIDENT-REVIEW.md)
- 样例：[复盘 Markdown 样例](../POSTMORTEM_SAMPLE.md) · 截图 `docs/evidence/ui/`（本地 M5 11 张、云端 M6 16 张、云端 M5 13 张、云端 M4 20 张、云端 M3 12 张）
- 求职材料：[简历 bullet](RESUME-BULLETS.md) · [面试 22 问](INTERVIEW-QA.md)

*最后更新：2026-12-30（M6 云端验收通过；待录屏、安全组收紧、v1.0、简历定稿）。*