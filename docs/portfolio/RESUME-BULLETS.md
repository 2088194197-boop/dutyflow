# 简历 bullet 与技能清单（DutyFlow 项目）

> 用途：把 DutyFlow 写成简历上的「项目经历」与技能栏；全部数字来自仓库/验收记录，面试可被追问到实现细节。
> 定位：**个人项目**（独立设计、开发、部署与验收；AI 辅助编码 + 自查/测试驱动）。求职方向：运维开发 / 自动化运维 / 云运维 / SRE / DevOps（初级/校招/1–3 年）。

---

## 1. 简历项目条目（推荐版，4 条 bullet）

**DutyFlow · 面向金融值班的可执行 Runbook 与应急审计平台** ｜ 个人项目 ｜ 2026.10–2026.12 ｜ Python / FastAPI / MySQL / Redis / RabbitMQ / Nginx / Docker Compose / Kubernetes(k3s) / Prometheus / Alertmanager

- **设计并实现「告警→事故→审批→执行→回滚→回放→证据包」应急闭环**：以 FastAPI + MySQL 为核心，Redis 做告警指纹去重（300s 窗口）、服务端会话与执行器分布式锁，RabbitMQ 做事件总线与通知幂等消费，Prometheus + Alertmanager 产生真实告警并经 webhook 建单；在阿里云 4C8G ECS 上以 **Compose 控制面 + 单节点 k3s 执行面** 部署，公网 8080 控制台 / 30080 行情入口，MySQL/Redis 仅经私网 `10.0.2.1` 暴露。
- **实现 Runbook DSL 与变更治理**：4 份 YAML 预案（只读排查 / 打维护页 / 回滚 / 关闭维护页），支持前置条件、dry-run 快照 SHA-256、四眼审批（2 人、发起人不可自审、一人一票、审批/执行 30 分钟窗口、并发 409）、交易时段（CST）破坏性操作冻结与管理员按日覆盖/break-glass；执行器以最小 RBAC ServiceAccount 执行真实 `kubectl rollout undo` / ConfigMap patch，**验证失败（HTTP 阈值 800ms、3 次尝试）自动回滚并打开 Nginx 维护页**，演练实测 1503ms 触发自动止损。
- **构建可验证审计链与证据体系**：事务内 `audit_chain_state` 单行锁 + 条件更新追加 SHA-256 哈希链，支持并发追加、删除状态行拒绝重建（防洗白）、逐条复算与断点定位；实现五层回放（UTC/CST 双时区，只读不重放）、人工复盘（缺项显式标「待补充」）与证据包导出（7 文件 + manifest 逐文件 SHA-256 / bundle 摘要 / 导出时整链校验，篡改即标 `invalid` 并给 `broken_at`）。
- **质量与交付**：编写 **177 个自动化测试**（pytest，SQLite + 内存后端，CI 可跑）与 5 个云端 smoke 脚本（M1–M5 共 56 步）；完成 M1–M6 云端验收与 11 张本地 + 29 张云端公网重放截图（M5 13 张 + M6 16 张）；整理 2026-12-28 上云故障复盘（11 个问题，含 MySQL REPEATABLE READ 读视图冻结、K8s 客户端 camelCase 序列化两个真实缺陷）；交付一键演示重置/造数（`demo_reset.sh` / `demo_seed.py`）、MySQL 备份与恢复演练脚本、5–8 分钟演示分镜与作品包，并用三轮云端演练修掉 2 个造数脚本缺陷、补内存端到端回归，最终在云上一键重置出 A/B/C 演示基线（审计链 41 条 valid）。

### 精简版（3 条 bullet，投递用）

- **DutyFlow（个人项目，Python 运维开发）**：在阿里云 ECS 上用 Compose + k3s 部署「告警→事故→四眼审批→K8s/Nginx 执行与验证→自动回滚→回放→复盘→证据包」闭环；Redis 负责告警去重/会话/执行锁，MySQL 存事实与 SHA-256 审计链，RabbitMQ 做通知幂等，Prometheus+Alertmanager 产生真实告警。
- 实现 4 份 Runbook DSL 预案与变更治理：dry-run 快照、2 人四眼审批、交易时段破坏性操作冻结、break-glass 留痕、最小 RBAC 执行器；验证失败（800ms 阈值、3 次尝试）自动回滚并打开维护页止损；审计链并发安全、可复算防篡改，导出带 manifest 哈希的证据包。
- 177 个 pytest 用例 + M1–M5 云端 smoke 全部通过；主导上云排障（MySQL 读视图冻结、K8s patch 序列化 500 等），沉淀故障复盘与一键演示/备份恢复脚本；项目 3 万行代码、M1–M6 七个阶段云端验收（M6 演示基线一键重置 + 16 张只读公网重放截图）。

---

## 2. 技能清单（按「熟练 / 掌握 / 了解」如实写）

| 类别 | 内容 |
| --- | --- |
| **语言** | Python（FastAPI、SQLAlchemy、pytest、asyncio 基础、标准库 CLI）；SQL；Bash；少量前端 JS/HTML/CSS（原生，无框架） |
| **数据与中间件** | MySQL 8（索引/事务/隔离级别/行锁/慢查询排查、mysqldump 备份恢复）；Redis 7（字符串/过期/SCAN、会话、分布式锁、去重）；RabbitMQ（队列/消费者/幂等、ack 重试思路） |
| **容器与编排** | Docker / Docker Compose；Kubernetes（Deployment/Service/NodePort/ConfigMap/Secret/RBAC/rollout undo/探针）；k3s 单节点安装与排障；镜像导入（docker save → ctr import） |
| **Web 与接入** | Nginx（反代、upstream、安全头、维护页/502 排障）；Prometheus（抓取、记录规则、告警规则）；Alertmanager（分组、webhook、silence）；Linux（Rocky/Ubuntu、systemd、ss、curl、日志排查） |
| **工程实践** | Git（分支、bundle 增量回传、历史整理）；pytest 单元/集成测试；冒烟脚本（stdlib，无第三方依赖）；故障复盘与文档；CI（GitHub Actions pytest） |
| **安全** | 登录会话（PBKDF2-HMAC-SHA256 600k、HttpOnly/SameSite、CSRF 同源表单、CSP/安全头）、最小权限 RBAC、密钥只落 `.env`/`chmod 600`、安全组最小开放 |

> 写简历时按 JD 排序：偏「运维开发」把 Python/MySQL/Redis/K8s 放前；偏「云运维/SRE」把 K8s/监控/故障复盘/备份恢复放前；偏「自动化」把 Runbook DSL/执行器/审批流放前。

---

## 3. 面试开场 90 秒（背诵版）

「我最近做了一个个人项目 DutyFlow，面向金融值班场景：把告警到事故、四眼审批、K8s/Nginx 执行验证、自动回滚、回放复盘、证据包做成闭环。架构是 Compose 控制面加 k3s 执行面：MySQL 存事实和审计链，Redis 做告警去重、会话和执行器分布式锁，RabbitMQ 做通知幂等，Prometheus 和 Alertmanager 产生真实告警。我最想讲的两个点是：第一，验证失败会自动回滚止损，演练里回滚后接口还是 1500 毫秒、超过 800 毫秒阈值，执行器自动打开 Nginx 维护页并把原因写入审计；第二，审计链是事务内单行锁加哈希链，导出证据包时会重新校验整条链，篡改能定位到具体记录。项目有 177 个测试，M1 到 M6 都在阿里云 4C8G 上验收过；演示前一键重置，就能得到三个事故基线：一个已恢复、一个待审批、一个自动回滚后恢复，还带一份云端验收记录和 16 张公网截图。」

---

## 4. 面试官可能追问的数字（背熟）

- 测试：**177 passed**（pytest；SQLite + 内存后端）。
- 云端 smoke：M1 10 步、M2 12 步、M3 14 步、M4 10 步、M5 10 步（全部在云上通过）。
- M4 云演练：rollback succeeded（rev 14→15）；故障演练 rolled_back（1503ms > 800ms，3 次尝试，维护页 503）；close succeeded（200）。
- M5 云：事故 14 回放 96 条（叙事 62 + 审计 34；5 层 = 事件 3 / 审批 20 / 执行 35 / 治理 4 / 审计 34）；复盘保存后整链 259→260、本事故 34→35；证据包 JSON 约 582KB / ZIP 约 587KB、7 文件 + manifest。
- M6 云基线：`demo_reset.sh --yes` 约 2 分钟重建 3 事故——A `INC-20261230-2FF4FA` 已恢复 + ZIP `EV-20261230-CAB596`、B `INC-20261230-34A1EE` 0/2 待审批、C `INC-20261230-8F83A6` 自动回滚（1504ms / 3 次）+ 恢复 + JSON `EV-20261230-C54768`；控制台 3/1/1/1、审批队列 `[1,0,0,3]`、审计链 41 条 valid、入口 `v1-good`；16 张只读公网重放截图。
- 审计链：`sha256(prev_hash|action|actor|incident_id|payload|created_at)`，`audit_chain_state` 单行锁；并发测试 20 线程。
- 资源：ECS 4C8G / 60G ESSD / 5M 按流量 / ¥180.84/年；Compose 9 服务 + k3s 3 个工作负载 + 单节点 k3s v1.37.4。
- 安全：PBKDF2-HMAC-SHA256 600,000 次；会话默认 12h；公网只开 8080/30080（验收时另有 SSH/ICMP/HTTP80，后续收紧）。

---

## 5. 不要过度声称（面试诚实边界）

- 这是**个人项目 + 单机环境**，不是生产系统；不要写「支撑高并发/高可用」「主导团队」等不实表述。
- Kubernetes 用的是 **k3s 单节点**（标准 K8s API、真实 Deployment/RBAC/rollout）；另在本地三台 Rocky 虚拟机上练过 kubeadm 一主二从，但不是 M4 验收环境。
- 执行器是**动作白名单**（K8s rollout undo、Nginx ConfigMap patch、HTTP 校验），不是通用远程执行/Ansible 替代品。
- AI 辅助：设计、编码与排障过程中使用 AI 助手提效；所有结论以代码、测试与云端验收证据为准（面试可现场打开仓库与 `docs/evidence/`）。
- 不要声称做过「真实券商生产系统改造」；实习经历与个人项目分开讲。

---

## 6. 投递时的作品链接/附件清单

- GitHub：<https://github.com/2088194197-boop/dutyflow>（README 含架构、部署、演示、验收索引）
- 一页纸：[docs/portfolio/ONE-PAGER.md](ONE-PAGER.md)
- 演示分镜：[docs/M6-DEMO-PLAYBOOK.md](../M6-DEMO-PLAYBOOK.md)（含 5–8 分钟分镜；录屏可后续补）
- 云端验收：[docs/evidence/M6-cloud-acceptance.md](../evidence/M6-cloud-acceptance.md)、[M5-cloud-acceptance.md](../evidence/M5-cloud-acceptance.md)、[M4-cloud-acceptance.md](../evidence/M4-cloud-acceptance.md)
- 复盘样例：[docs/POSTMORTEM_SAMPLE.md](../POSTMORTEM_SAMPLE.md)（Markdown 可直接作附件）
- 故障复盘：[docs/M4-CLOUD-INCIDENT-REVIEW.md](../M4-CLOUD-INCIDENT-REVIEW.md)（体现排障方法论）
- 截图：`docs/evidence/ui/cloud-m6/`（16 张）、`cloud-m5/`（13 张）、`m5-*.png`（11 张）、`cloud-m4/`（20 张）

*最后更新：2026-12-29。*