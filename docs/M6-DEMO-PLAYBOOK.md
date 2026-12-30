# M6 演示收尾手册：演示数据重置、5–8 分钟演示分镜、备份恢复与安全收尾

> 适用版本：DutyFlow M6（`main`，含 M5 回放/复盘/证据包与 M6 演示收尾脚本）。
> 面向对象：需要在云主机（或本地完整 Compose+k3s 环境）上反复演示 DutyFlow、并准备作品集/面试讲解的维护者。
> 关联文档：[README](../README.md)、[ROADMAP](ROADMAP.md)、[M4-EXECUTOR](M4-EXECUTOR.md)、[M4-K3S-INSTALL](M4-K3S-INSTALL.md)、[M5-REPLAY-POSTMORTEM](M5-REPLAY-POSTMORTEM.md)、[POSTMORTEM_SAMPLE](POSTMORTEM_SAMPLE.md)、[M5 云端验收](evidence/M5-cloud-acceptance.md)。

---

## 1. 这一包解决什么问题

演示/面试前最怕三件事：库里堆满演练垃圾数据、每次演示从不同起点开始、讲不清「哪一步是系统真做的」。M6 收尾包把这三件事一次性处理：

| 产物 | 作用 |
| --- | --- |
| `scripts/demo_reset.sh` + `scripts/reset_demo.py` | 一键清空业务数据（事故/告警/计划/审批/步骤/复盘/导出/通知/审计链/冻结覆盖），重置审计链状态行与自增，清 Redis `dutyflow:*`、RabbitMQ 队列、演示服务延迟；保留 `users` 与 `schema_migrations`；必须 `--yes`，默认不可逆清空前有提示，支持 `--dry-run` / `--skip-*`。 |
| `scripts/demo_seed.py` | 在干净库上重建 **3 个真实链路事故**（A 已恢复 / B 待处置待审批 / C 处理中已自动回滚并恢复），真实调用 K8s、Nginx、Prometheus、Alertmanager、webhook、审批与执行器；约 1.5–2.5 分钟。 |
| `scripts/backup_mysql.sh` | 宿主机 MySQL 逻辑备份（`mysqldump --single-transaction`），校验非空 / `Dump completed` / 表数 / SHA-256，`chmod 600`，默认写入 `/opt/dutyflow-backup/dutyflow-<tag>-<时间>.sql`。 |
| `scripts/restore_mysql.sh` | 从备份恢复：先自动 `pre-restore` 安全备份 → 停 app/notifier → 导入 → 打印事故/审计条数 → 清 Redis 去重键 → 起 app/notifier + 重启 nginx + 轮询 healthz/readyz。 |
| 本手册 | 演示基线、分镜脚本、备份恢复演练、安全组收紧步骤、云端试跑命令与排障。 |

**设计原则**：演示数据必须由**真实业务路径**产生（真实告警、真实审批、真实执行器动作、真实审计链），不是直接往表里插假数据；否则「回放/复盘/证据包」就没有可信度。`demo_seed.py` 只负责「触发真实链路」，不伪造记录。

---

## 2. 演示基线（一次 `demo_reset.sh --yes` 后应看到的终态）

`bash scripts/demo_reset.sh --yes` = 清空 + 造数，约 2–4 分钟（含告警静默等待）。成功结束后：

### 2.1 三个事故

| 事故 | 终态 | 故事线 | 复盘 | 导出 |
| --- | --- | --- | --- | --- |
| **A**（`v2-bad-demo-<stamp>`，已恢复） | 已恢复 `resolved` | 注入 v2-bad(1500ms) → 真实 HighLatency(critical) 告警 → 建单 → ack → rollback 计划（`rollback-market-query`）→ 双人四眼审批 → 执行器回滚到 v1-good（succeeded，6 步=5 完成+1 跳过回滚）→ 同组 resolved 告警（不自动关单）→ 值班员 resolve → 复盘 5 字段全填 | 已完成 | ZIP 证据包 1 次 |
| **B**（`v1-good`，待处置） | 待处置 `open` | 合成 ErrorRateHigh(warning) 告警 → 建单（不 ack）→ `open-maintenance-page`（中风险破坏性）计划 → 提交审批停在 0/2（不投票）→ 审批队列留 1 张可操作卡片、控制台顶部提示「1 份处置计划等待审批」 | 未填写 | 未导出 |
| **C**（`v3-bad`→`v4-bad`，处理中） | 处理中 `acknowledged` | 注入 v3-bad → 再注入 v4-bad → 真实 HighLatency 告警 → 建单 → ack → rollback 计划（回滚到上一版 v3-bad，仍 1500ms）→ 双人审批 → 执行器验证失败**自动回滚**：r1 打开 Nginx 维护页（入口 503）、`rolled_back`（响应 1500ms 超 800ms 阈值、3 次尝试）→ 恢复 Deployment 为 v1-good → `close-maintenance-page` 计划/审批/执行 → succeeded（入口 200）→ 复盘只填「影响补充 + 根因分析」 | 待补充 3 项（处置复盘/改进项/负责人） | JSON 证据包 1 次 |

### 2.2 终态核对表

| 位置 | 期望 |
| --- | --- |
| 控制台 `/` | 全部 3 / 待处置 1 / 处理中 1 / 已恢复 1；顶部提示「1 份处置计划等待审批」；侧栏审批队列徽标 `1`；审计链「校验通过」 |
| 审批队列 `/approvals` | 待审批 1（B 的 open-maintenance 计划 0/2）；已通过·等待执行请求 0；执行队列 0；已终结 3（A 已完成、C 回滚已回滚止损、C 关闭维护页已完成）；历史计划 3 行 |
| 复盘台账 `/replay` | 事故 3 / 待补充 2 / 复盘已完成 1 / 证据包导出 2；A「已完成 + 已导出」、C「待补充 3 项 + 已导出」、B「未填写 + 未导出」 |
| 事故 A 回放 | 含事件 / 审批 / 执行 / 治理 / 审计五层；验证样本显示「HTTP 200 / 耗时 118ms 左右 / 通过」；审计链 `valid` |
| 事故 C 回放 | 执行层含「验证未通过，自动回滚止损」、r1「验证失败时打开 Nginx 维护页」成功、`/quote` 验证失败样本 3 次（1500ms 左右）；后期 close 计划 succeeded |
| 审计链 | `GET /api/v1/audit/verify` → `valid=true`；非交易时段约 39 条；交易时段多 2 条临时冻结覆盖/清除（2026-12-30 10:30 CST 第四次云上造数实测 41 条） |
| 行情入口 `http://<公网IP>:30080/` | HTTP 200，`application/json`，`version=v1-good`；维护页已恢复 normal（503 已解除） |
| k3s | `market-query-svc` 镜像/环境回到基线（`APP_VERSION=v1-good`、`DEFAULT_LATENCY_MS=0`）；`market-entry` ConfigMap `data.mode=normal` |
| 冻结覆盖 | 已清空（`GET /api/v1/config/change-window` 的 `override_mode=null`），恢复按交易时段自动冻结 |

> 若交易时段运行：`demo_seed.py` 会临时用管理员 `force_open` 并**在 finally 无条件清除**；审计链会多出「设置人工冻结覆盖 / 清除人工冻结覆盖」2 条（属真实治理记录，演示时正好可讲「冻结窗口与 break-glass」）。

### 2.3 演示账号

- 密码只保存在服务器与本机 `deploy/demo_users.txt`（gitignored，**不进仓库/文档**）；管理员 `opsadmin` 用 `.env` 里的初始密码（交互输入或 `DUTYFLOW_ADMIN_PASSWORD`）。
- 角色：`opsadmin` 管理员（可操作/审批/冻结覆盖）；`oncall` 值班员（创建/提交计划、执行）；`approver1`、`approver2` 审批人（四眼审批；发起人不能自审）。
- 重置会清 Redis 会话 → 所有浏览器需重新登录，属预期行为。

---

## 3. 一键重置 / 只清空 / 只造数

### 3.1 常用命令（云主机 `/opt/dutyflow`，root）

```bash
cd /opt/dutyflow
export PATH=/usr/local/bin:$PATH          # k3s 的 kubectl 在 /usr/local/bin

# 推荐：清空 + 造 3 个事故（演示前跑这一条）
bash scripts/demo_reset.sh --yes

# 只清空，不造数（要干净空库时）
bash scripts/demo_reset.sh --yes --clean-only

# 只造数（库已经是 0 事故、0 计划时）
bash scripts/demo_reset.sh --seed-only

# 预演：只打印将删除的表行数与造数步骤，不改任何数据
docker compose exec -T app python scripts/reset_demo.py --dry-run
python3 scripts/demo_seed.py --dry-run
```

**先决条件**：

1. 已同步到含 M6 脚本的 `main`，并**重建 app 镜像**（`reset_demo.py` 在 app 容器内执行，镜像构建时 `COPY scripts/`；宿主机脚本直接来自 git 检出）：`docker compose up -d --build app`。
2. `.env` 存在且含 `WEBHOOK_TOKEN`、`ADMIN_USERNAME`；`deploy/demo_users.txt` 存在（4 行 `账号=密码`）；`kubectl` 可用；`127.0.0.1:8080/9090/9093`、`10.0.2.1:30002`、`10.0.2.1:30080` 可达。
3. 仅用于演示/测试环境——**会不可逆清空业务数据**。真实数据先 `bash scripts/backup_mysql.sh`。
4. 库必须干净（0 事故 / 0 计划）才能造数；不干净时脚本会提示先 `bash scripts/demo_reset.sh --yes`。

### 3.2 `reset_demo.py` 具体清什么（在 app 容器内）

- 单事务删除：`notifications`、`evidence_exports`、`incident_postmortems`、`runbook_run_steps`、`runbook_approvals`、`runbook_runs`、`incident_events`、`alerts`、`incidents`、`audit_logs`、`freeze_overrides`；重置自增；把 `audit_chain_state` 置回 GENESIS（`last_hash=64 个 0`、`last_id=0`、`entries=0`），重置后新审计链从空链开始且 `audit/verify` 仍为 valid。
- 保留：`users`、`schema_migrations`（演示账号不重建）。
- 清 Redis `dutyflow:*`（会话、告警去重键、执行器锁）；清 RabbitMQ 两个队列（`dutyflow.events` / 通知消费队列）的消息；把 Compose 演示服务注入延迟归零（`POST /admin/latency?ms=0`）。
- Redis / RabbitMQ / 演示服务不可用时**只告警不阻断** DB 重置（DB 是唯一事实来源）；但旧会话/去重窗口/锁可能残留，演示前建议确认三者健康。
- 不触碰 k3s / Nginx 入口——K8s 版本与维护页由 `demo_seed.py` 的基线复位负责。
- 参数：`--yes`、`--dry-run`、`--skip-redis`、`--skip-mq`、`--skip-service`。

### 3.3 `demo_seed.py` 具体做什么（宿主机，stdlib + kubectl）

1. 读取 `.env` 与 `deploy/demo_users.txt`；检查 `kubectl`、webhook token；交互读 admin 密码（或 `DUTYFLOW_ADMIN_PASSWORD`）；登录 4 个账号。
2. 预检：`/api/v1/incidents` 必须为空；`kubectl apply -f deploy/k8s` 复位基线（v1-good/0ms、entry normal），等待入口 200 且版本 v1-good。
3. 冻结窗口处理：`GET /api/v1/config/change-window` 若 `frozen=true`，管理员 `PUT /api/v1/config/change-window/override` 设当天 `force_open`（记录待清理）。
4. **Alertmanager 临时静默**：`POST http://127.0.0.1:9093/api/v2/silences`，匹配 `alertname=~HighLatency|ErrorRateHigh`、持续 360 秒，防止造数注入的延迟触发真实告警多建事故；结束时轮询 Prometheus `api/v1/alerts` 确认本批 release（v2/v3/v4-bad-demo-<stamp>）无活动告警（连续 2 次，最多约 90 秒）后删除静默；超时则保留静默到自动过期并提示；`--skip-silence` 可跳过（若环境无 Prometheus/Alertmanager）。
5. 依次执行 A → B → C 三条真实链路（合成 webhook 的 groupKey 带独立 `run=demo-<stamp>-a|b|c`，不会与真实告警合并）。
6. `finally` 无条件：`kubectl apply` 恢复 v1-good + entry normal；清除临时冻结覆盖；处理静默；打印最终校验（事故数/状态、审批队列、复盘台账、入口版本、审计链）。
7. 任何一步失败：`SeedFailure`/`ApiError` 打印失败步骤与原因、非 0 退出；重跑前先 `bash scripts/demo_reset.sh --yes`（库已非空）。

参数：`--dry-run`、`--skip-silence`、`--base-url`（默认 `http://127.0.0.1:8080`）、`--query-base`（默认 `http://10.0.2.1:30002`）、`--entry-base`（默认 `http://10.0.2.1:30080`）、`--prometheus-url`、`--alertmanager-url`、`--demo-users`、`--env-file`、`--webhook-token`、`--admin-username`、`--silence-seconds`。

---

## 4. 5–8 分钟演示分镜（建议 6 分 30 秒）

> 提前 5 分钟：`bash scripts/demo_reset.sh --yes`；打开三个浏览器标签（`http://<IP>:8080` 登录页、`http://<IP>:30080/` 行情入口、`docs/evidence/ui/cloud-m5/` 备播截图）。演示中先用 `oncall` 登录讲业务，需要看审批/管理员时再切账号（或提前准备三个窗口）。

| 时间 | 画面 / 操作 | 口播要点 | 验收点 |
| --- | --- | --- | --- |
| 0:00–0:30 | 登录页 → 登录 `oncall` → 控制台 | 「DutyFlow 不是工单/告警转发器，而是面向金融值班的**可执行 Runbook 与应急审计平台**：告警→事故→四眼审批→K8s/Nginx 执行与验证→自动回滚→回放→复盘→证据包，全部记录进一条可验证的 SHA-256 审计链。今天用 3 个真实事故串起来。」 | 登录页 M5 文案/5 步证据链；控制台 3 条事故、顶部「1 份待审批」、审批队列徽标 1 |
| 0:30–1:15 | 事故 A（已恢复）详情 →「执行与验证记录」→ 回放与复盘 | 「A 是真实链路：K8s 发布 v2-bad 延迟 1500ms → Prometheus 规则触发 HighLatency → Alertmanager webhook 建单、Redis 指纹去重 → 值班员 ack → 回滚预案 dry-run 固化 SHA-256 快照 → approver1/approver2 四眼审批 → k3s executor 执行 `kubectl rollout undo` 回滚到 v1-good，/healthz 与 /quote 验证通过；告警恢复只更新告警不自动关单，值班员确认后 resolve。」 | 详情时间线覆盖「建档→收到告警→确认→计划/审批→执行→恢复→复盘→导出」；执行轨迹 6 步（5 完成 + 回滚步骤「未触发回滚」）；「验证通过」徽标；回放页 6 个层 chip 与进度；复盘「已完成 + Markdown 下载」；证据包「整链校验通过」+ 7 文件 + 导出记录 |
| 1:15–2:15 | 事故 B（待处置，0/2 待审批）→ 审批队列 | 「B 是待处置事故，`open-maintenance-page` 中风险计划已提交审批，停在 0/2：默认 2 名审批人通过、发起人不能自审、同一人只能投一票、30 分钟窗口；审批人登录后会在队列看到可投票卡片。若当前是交易时段（9:15–11:30 / 13:00–15:00），破坏性计划默认冻结，紧急放行必须写明 break-glass 原因；管理员可按日覆盖冻结窗口并写审计。」 | 事故 B 状态「待处置」；处置预案卡片按钮；审批队列 1 张 pending、0/2 进度条、历史 3 行；顶部冻结 chip 与「变更冻结窗口」面板（管理员才可覆盖） |
| 2:15–3:30 | 事故 C（处理中）→ 回放页执行层 / 自动回滚 run | 「C 是最能体现价值的一段：注入 v3-bad 后再注入 v4-bad，回滚计划会滚到上一版 v3-bad，但仍超阈值——执行器在验证 /quote 时实测约 1500ms > 800ms（3 次尝试），**自动执行回滚步骤**：打开 Nginx 维护页（入口 503）、标记 `rolled_back` 并写回滚原因；之后值班员恢复 Deployment 并走 close-maintenance 计划恢复入口 200。」 | 回放执行层有「验证未通过，自动回滚止损」；失败样本 3 条；r1 维护页步骤成功；close 计划 succeeded；打开 `http://<IP>:30080/` 显示 200 JSON v1-good |
| 3:30–4:40 | 回放与复盘 `/replay` → 事故 A 回放（点「下一步」/切「审计」层）→ 复盘表单保存 → 导出证据包 | 「回放是**记录重放，不是重新执行**：五层时间线（事件/审批/执行/治理/审计）都带 UTC 与 CST 双时间；默认不含审计层避免哈希淹没故事，审计层可单独看哈希明细。复盘由系统自动生成事实（摘要/时间线/处置/验证证据），人工只填影响补充、根因、处置复盘、改进项与负责人，缺项显式标『待补充』不编造。导出证据包时**重新校验整链**，把 audit_valid_at_export、7 个文件 SHA-256 与 manifest/bundle 摘要写进 manifest，导出动作本身再追加一条 `evidence.exported` 审计；篡改后导出会标 invalid 并给出断点。」 | 回放逐步播放/上一步/下一步/播放/层切换/进度；复盘保存后 notice 与审计 +1、治理层多一条；ZIP/JSON 导出后导出记录 + 整链仍 valid |
| 4:40–5:30 | 架构图/终端（可选）：`docker compose ps`、`kubectl -n dutyflow get pods,svc,deploy`、登录后的回放页审计链校验 | 「架构是 **Compose 控制面 + k3s 执行面**：MySQL 存事故/计划/步骤/复盘/导出与审计链状态行；Redis 做告警指纹去重、会话、执行器分布式锁；RabbitMQ 做事件总线与值班群通知幂等消费；Nginx 是控制台入口并保护 30080 行情入口；Docker 管控制面，k3s 跑行情服务/入口/执行器，执行器用最小 RBAC + Secret 只动指定 Deployment/ConfigMap；Prometheus+Alertmanager 产生真实告警；审计链用 `audit_chain_state` 单行锁 + 条件更新保证并发安全。」 | 9 个 Compose 服务 Up；k3s 3 个工作负载 Running；30080 200；回放页「审计链校验通过」 |
| 5:30–6:30 | 收尾：展示复盘 Markdown / 证据包文件 / `docs/POSTMORTEM_SAMPLE.md`；说明边界与后续 | 「做成了什么：M1 告警建档与审计链 → M2 真实告警+状态机+通知 → M3 预案 DSL+四眼+冻结 → M4 k3s/Nginx 执行与验证回滚 → M5 回放/复盘/证据包 → M6 演示重置与备份恢复，全部在阿里云 4C8G 上验收。边界也说清楚：单节点 k3s、执行器动作白名单有限、证据包含敏感信息不可公开、导出非幂等。下一步是演示视频、简历/一页纸与 Grafana/Loki 可选加分。」 | 作品集材料齐全：11 张本地 `m5-*.png` + 13 张云端 `cloud-m5/*.png` + 验收记录 + 复盘样例 |

**备用讲解点（被追问时用）**：

- 为什么不是 PagerDuty/Rundeck/Ansible/AIOps：本项目把「告警去重→事故档案→四眼审批→执行→验证→回滚→回放→复盘→证据包」做成一条可验证链路，且针对金融交易时段冻结、break-glass、审计链防篡改；PagerDuty 偏通知/值班，Rundeck/Ansible 偏任务执行但缺事故档案与审计链，Chaos 偏故障注入，AIOps 偏分析。
- 为什么不用 K8s Operator / 消息队列做审计：审计链要求强一致顺序与可复算，`audit_chain_state` 单行锁 + 事务内追加 + 导出时复核比异步审计更可证；RabbitMQ 只用于通知等最终一致事件。
- 为什么回放不做成重新执行：回放必须只读、可重复、不产生副作用，才能作为证据；重新执行是执行器的职责且需要新的审批。
- 数据规模：演示库 3 事故、~37 审计；云端历史演练库 14 事故、4 个 run、23 步、~265 审计（见 M5 验收）。

---

## 5. 备份与恢复演练

### 5.1 备份

```bash
cd /opt/dutyflow
bash scripts/backup_mysql.sh                    # 默认 tag=m6，输出 /opt/dutyflow-backup/dutyflow-m6-<YYYYmmdd-HHMMSS>.sql
bash scripts/backup_mysql.sh --tag after-demo   # 自定义标签
bash scripts/backup_mysql.sh --out-dir /data/backups
```

脚本行为：`mysqldump --single-transaction --default-character-set=utf8mb4` → 校验文件 ≥1024 字节、结尾含 `Dump completed`、`CREATE TABLE` 数 ≥12（不足仅警告）→ `chmod 600` → 打印路径、大小、表数、SHA-256。**只读方式**不会停服务；建议演示/演练/改配置前先跑一次。

### 5.2 恢复演练（建议在演示前完整走一遍，约 2–3 分钟）

```bash
cd /opt/dutyflow

# 1) 记录当前状态（备份前）：healthz/readyz 可匿名访问；审计链状态在登录后的 /replay 或事故回放页查看
curl -sS http://127.0.0.1:8080/healthz; echo

# 2) 先备份
bash scripts/backup_mysql.sh --tag drill-before

# 3) 制造可感知的变化（三选一）：重置成空库 / 跑 demo_seed / 在 UI 里 resolve 一条事故或导出一次证据包
bash scripts/demo_reset.sh --yes --clean-only
curl -sS -o /dev/null -w 'incidents page anon=%{http_code}\n' http://127.0.0.1:8080/incidents/1

# 4) 从备份恢复（会先自动做 pre-restore 安全备份）
bash scripts/restore_mysql.sh /opt/dutyflow-backup/dutyflow-drill-before-<时间>.sql --yes
```

恢复脚本 6 步：① 自动 `backup_mysql.sh --tag pre-restore`；② `docker compose stop app notifier`（约 10–30 秒不可用）；③ `mysql < 备份文件`；④ 查 `incidents` / `audit_logs` 条数并打印；⑤ 清 Redis `dutyflow:alertgroup:*`（避免旧告警去重键把恢复后的告警吞掉）；⑥ `docker compose up -d app notifier` + `restart nginx` + 轮询 `healthz`/`readyz`。

### 5.3 演练验收清单

- [ ] `restore_mysql.sh` 退出码 0，输出 `恢复后：incidents=N 条，audit_logs=M 条`，且 N/M 与备份时一致。
- [ ] `curl -sS http://127.0.0.1:8080/healthz` 返回 `status=ok`；`readyz` 为 `database=ok,dedupe=ok,dedupe_backend=redis`。
- [ ] 重新登录控制台：事故列表回到备份时状态（步骤 3 的改动消失）。
- [ ] 打开任一事故的「回放与复盘」：页面显示「审计链校验通过」（回放 API `audit.valid=true`；`/api/v1/audit/verify` 需登录会话，未登录 curl 返回 401 属预期）；证据包导出正常、`audit.valid` 正常。
- [ ] 提前准备的下一次演示：再跑 `bash scripts/demo_reset.sh --yes` 即可回到统一基线。

> 注意：恢复会丢失备份时间点之后的**全部**写入（含之后的登录审计、导出记录）；回放/复盘/证据包不需要额外迁移；旧浏览器会话若失效请重新登录。恢复后如出现 502，执行 `docker compose restart nginx`（upstream IP 缓存，见 M1 教训）。

---

## 6. 安全收尾（演示前/验收后做）

### 6.1 安全组入方向（阿里云 ECS 控制台）

当前入方向（见 M4/M5 验收截图）：`30080/30080`、`8080/8080`、`SSH(22)` 来源 `0.0.0.0/0`、`ICMP`、`HTTP(80)`。

| 规则 | 动作 | 说明 |
| --- | --- | --- |
| `HTTP(80)` | **删除** | 未使用（8080 是控制台、30080 是行情入口）；M4 验收时已确认公网 80 无 HTTP 服务。 |
| `SSH(22)` | **限源**为你的出口 IP `/32`（或公司/家庭网段） | **改之前先另开一个 SSH 会话保持登录**，新开会话验证能连再关旧会话；若出口 IP 会变，保留一条备用路径或临时改回。 |
| `8080` | 保留 `0.0.0.0/0` | 控制台（需公网访问；登录 + 会话 + 安全头）；若要更严可临时限源，面试官/演示前记得放开。 |
| `30080` | 保留 `0.0.0.0/0` | 演示行情入口（只读 JSON/维护页；无写接口）。 |
| `30002`、`3306`、`6379`、`6443`、`9090`、`9093`、`15672` | **不要放行** | 均为内网/本机回环；公网探测已确认不可达（应用层）。 |
| `RDP(3389)` | 已删除 | 保持删除。 |

### 6.2 凭据与文件

- 演示账号密码只在服务器 `/opt/dutyflow/deploy/demo_users.txt` 与本机 `deploy/demo_users.txt`；管理员在 `.env`（`chmod 600`）；**不要**把 `.env`、`demo_users.txt`、备份 `.sql` 提交进仓库/发群。
- 备份文件默认 `chmod 600`，放 `/opt/dutyflow-backup/`；如需删除旧备份，先确认最新可恢复备份。
- 证据包（`EV-*.zip/json`）含告警载荷、审计 payload 与人员操作记录，**不要公开上传**；作品集只放脱敏截图与 Markdown 样例（如 `docs/POSTMORTEM_SAMPLE.md`）。
- 若曾把密码粘贴进聊天/文档：演示前轮换演示密码（`scripts/seed_users.py --rotate` 或重写 `demo_users.txt` + `--rotate`），管理员改 `.env` 的 `ADMIN_PASSWORD_HASH` 并重建 app。

### 6.3 资源

- ECS 到期日 **2027-01-23 23:59:59**（华南1 深圳，4C8G，¥180.84/年，5M 按流量）：作品集跨 2 月需续费/迁移；到期前备份 `/opt/dutyflow-backup/`、`.env`、`deploy/demo_users.txt` 与 `docs/evidence/`。
- 30080 无 `Cache-Control`，浏览器可能启发式缓存旧页面/旧 200；验证维护页/恢复时加 `?v=时间戳` 或 Ctrl+F5（见 M4 复盘 E9）。

---

## 7. 云端执行步骤（M6 上线；2026-12-30 已完成）

> **已验收**：2026-12-30 云上 `/opt/dutyflow` 已到 `2809470`，仅同步代码后重跑 `demo_reset.sh --yes`（无 rebuild/迁移）即成功；8 个主机证据、16 张只读公网重放截图与验收记录见 [M6 云端验收](evidence/M6-cloud-acceptance.md)。以下步骤保留为首次上线/下次重置与升级参考；本次首跑曾需 `docker compose up -d --build app`，后续 M6 修复只改脚本，无需重建。

云上原本为 M5 验收版本 `a3e0865`（`c2b9a52` 为验收文档/证据提交）；M6 上线（含首跑修复）需同步到最新 `main`（本次最终到 `2809470`）：

```bash
cd /opt/dutyflow
export PATH=/usr/local/bin:$PATH

# 1) 同步（先挪走未跟踪证据，避免挡 merge；git fetch 偶发超时，重试或加 HTTP/1.1 并核对 git log -1）
mkdir -p /opt/dutyflow-backup/m6-old && mv docs/evidence/M5-* /opt/dutyflow-backup/m6-old/ 2>/dev/null || true
git -c http.version=HTTP/1.1 fetch https://github.com/2088194197-boop/dutyflow.git main && git merge --ff-only FETCH_HEAD
git log --oneline -1        # 应为含最新 M6 修复的 main 提交（≥ 34cda8c）

# 2) 重建 app（reset_demo.py 在容器内；同时重建 notifier 可选）
docker compose up -d --build app
docker compose restart nginx
sleep 5; curl -sS http://127.0.0.1:8080/healthz; echo

# 3) 先备份（M6 会把库清空重建）
bash scripts/backup_mysql.sh --tag pre-m6

# 4) 演练一次恢复（可选但推荐）：备份→清空→恢复→核对，见第 5 节

# 5) 一键演示基线（清空 + 造 3 个事故；约 2–4 分钟，交互输入管理员密码）
bash scripts/demo_reset.sh --yes 2>&1 | tee docs/evidence/M6-demo-reset.txt
```

期望 `demo_reset.sh` 末尾打印「控制台 / 入口 / 账号 / 分镜文档 / 重置命令」，且 `demo_seed.py` 校验通过。随后：

```bash
docker compose ps > docs/evidence/M6-compose.ps.txt
kubectl -n dutyflow get pods,svc,deploy -o wide > docs/evidence/M6-k8s-workloads.txt
curl -sS http://127.0.0.1:8080/healthz > docs/evidence/M6-healthz.json
curl -sS http://127.0.0.1:8080/readyz > docs/evidence/M6-readyz.json
curl -sS http://127.0.0.1:30080/ > docs/evidence/M6-entry.json
docker compose logs --tail=300 app > docs/evidence/M6-app.log
bash scripts/backup_mysql.sh --tag m6-demo 2>&1 | tee docs/evidence/M6-backup.txt
```

> 说明：`/api/v1/audit/verify` 与 `/api/v1/config/change-window` 需要登录会话，未登录 `curl` 返回 401，因此不单独采集；审计链 `valid` 与「临时冻结覆盖已清除」分别见 `M6-demo-reset.txt` 的 `[核对]`、`[清理]` 输出（也可登录后在回放页/审批队列页面复核）。若云端留有旧版采集的 `M6-audit-verify.json` / `M6-change-window.json`（内容为 401），先 `rm -f docs/evidence/M6-audit-verify.json docs/evidence/M6-change-window.json`。

`M6-*` 证据回传本机：`scp "root@47.106.37.90:/opt/dutyflow/docs/evidence/M6-*" "D:\dsh\dutyflow\docs\evidence\"`（`M6-app.log` 需 `git add -f`）。

**验收点**：`demo_reset.sh --yes` 一次成功且终态与第 2 节一致；`backup_mysql.sh` 备份文件生成、≥12 表、SHA-256 已打印；`restore_mysql.sh` 演练成功且 healthz/readyz/回放/审计链正常；安全组收紧完成；演示分镜可独立走完 5–8 分钟。

---

## 8. 排障

| 现象 | 原因 / 处理 |
| --- | --- |
| `未找到 kubectl` / `kubectl: command not found` | `export PATH=/usr/local/bin:$PATH`（k3s 的 kubectl 在 `/usr/local/bin`）；`sudo` 的 secure_path 不含该目录，脚本已自动补。 |
| `未读取到演示账号` | `deploy/demo_users.txt` 不存在或格式不是 `账号=密码`；在云上从 `/opt/dutyflow/deploy/demo_users.txt` 补齐。 |
| `未读取到 WEBHOOK_TOKEN` | `.env` 缺 `WEBHOOK_TOKEN`；`demo_reset.sh` 检测到 `.env` 缺失会提前退出。 |
| 预检「库非空（N 条事故 / M 条计划）」 | 先 `bash scripts/demo_reset.sh --yes --clean-only` 再 `--seed-only`（或直接 `--yes` 全流程）。 |
| 造数长时间停在「等待本批告警消失」 | Prometheus 仍有 v2/v3/v4-bad-demo-<stamp> 活动告警，等待最多约 90 秒；超时会保留临时静默（6 分钟自动过期）并继续；也可 `--skip-silence` 跳过；之后 `curl -sS http://127.0.0.1:9090/api/v1/alerts` 确认。 |
| 多出第 4 个事故 | 真告警在静默创建前/删除后触发、或合成 groupKey 与真实告警撞组；先 `bash scripts/demo_reset.sh --yes` 重跑，确认 `127.0.0.1:9093` 可达并给静默留 1–2 秒生效时间；确保只有本批 release 在注入延迟。 |
| 交易时段造数后仍显示冻结 | `demo_seed.py` 的 `finally` 会 `DELETE /api/v1/config/change-window/override`；若手工中断（Ctrl+C）可能残留覆盖：管理员在审批队列「变更冻结窗口」点清除，或 `DELETE /api/v1/config/change-window/override`。 |
| 造数后 k3s 还是 v2/v3/v4-bad | `finally` 的 `kubectl apply -f deploy/k8s` 失败/被中断；手动执行 `kubectl -n dutyflow apply -f deploy/k8s && kubectl -n dutyflow rollout status deploy/market-query-svc`，确认 `kubectl -n dutyflow get deploy market-query-svc -o jsonpath='{.spec.template.spec.containers[0].env}'` 回到 v1-good。 |
| 入口 30080 仍 503 | 维护页未恢复：`kubectl -n dutyflow get configmap market-entry-conf -o jsonpath='{.data.mode}'` 应为 normal；否则 `kubectl -n dutyflow apply -f deploy/k8s/20-market-entry.yaml`，或走 close-maintenance 预案；等 reloader 数秒。 |
| 重置后仍能操作/数据看起来没清 | 浏览器旧 Cookie 已被清 Redis 会话（应回登录页）；若确认未清，检查 `reset_demo.py` 输出与 `audit/verify`；`docker compose logs --tail=50 app`。 |
| 未登录 `curl /api/v1/audit/verify` 或 `/api/v1/config/change-window` 返回 401 | 这两个 API 需要登录会话（设计如此）；用登录后的回放页/审批队列页面、或 `M6-demo-reset.txt` 的 `[核对]`/`[清理]` 输出复核，不要把它们当故障。 |
| `backup_mysql.sh` 报「无法写入备份目录」 | 目标目录不可写；用 `--out-dir` 指到可写目录，或 `mkdir -p /opt/dutyflow-backup && chmod 700`（root 下默认可写）。 |
| `restore_mysql.sh` 报「备份缺少 Dump completed」 | 文件被截断或非 mysqldump 输出；换一份备份；`tail -n 5 文件` 确认。 |
| 恢复后 502 / 一直 healthz 失败 | `docker compose restart nginx`（upstream 缓存）；`docker compose logs --tail=80 app` 看连接/迁移错误；确认 MySQL 容器 healthy。 |
| `demo_reset.sh` 报「这是破坏性操作」 | 必须显式加 `--yes`（`--clean-only`/默认清空步骤都需要；`--seed-only` 不需要）。 |
| 云上 `git fetch` 超时/HTTP2 错误 | 用 `git -c http.version=HTTP/1.1 fetch ...`；失败后 `git log -1` 确认 HEAD；必要时本地 `git bundle` 增量回传（见 M4 复盘 E6）。 |

---

## 9. 本地验证记录（2026-12-29）

- `pytest -q`：**177 passed, 1 warning**（20.1s；SQLite + 内存后端，不依赖云上服务）。
  - `tests/test_m6_demo_reset.py` 9 例：DB 清空/保留 users+migrations/审计状态行回 GENESIS/自增重置/Redis/MQ/演示服务 stub/`--yes`/`--dry-run`/`--skip-*`；
  - `tests/test_m6_demo_seed.py` 12 例：短文本/静默等待三路/预检 fail-fast/`--dry-run`/A-B-C 编排（fake API）/cleanup 复位/静默创建删除/告警恢复后事故必须保持 `acknowledged`（首跑失败回归）/`entry_ready` 入口恢复 200 且版本匹配（二次重跑失败回归）；
  - `tests/test_m6_demo_seed_e2e.py` 2 例（内存端到端，0.2s）：`FakeWorld` 模拟登录/webhook/事故/审批/执行/回放接口 + `FakeKubectl` 模拟 K8s 基线/版本注入，完整跑通 `demo_seed.main()` 并断言 A/B/C 终态与导出、以及中途失败时 `finally` 清理复位——可捕获首跑 A 步断言错与二次重跑 C 步入口探测 lambda 错；
  - 既有 M1–M5 用例全部保持通过（含 M5 复盘 Markdown 表格完整性回归：步骤表必须连续，验证样本在表后独立成段）。
- shell 脚本：`bash -n` 三个脚本通过；WSL 桩测试（假 docker/curl）验证 backup 输出 12 表/600 权限/SHA、restore 无 `--yes` 拒绝、restore 全流程（安全备份→停服务→导入→计数→清 Redis→起服务→restart nginx→healthz/readyz）、demo_reset `--help` 与风险提示。
- 本地 `demo_seed.py` 的完整 K8s 端到端未在 Windows 本机执行（无 k3s/kubectl 环境）；编排逻辑由 `tests/test_m6_demo_seed.py` 与 `tests/test_m6_demo_seed_e2e.py` 的 fake 后端覆盖，真实链路由云端造数与验收覆盖（见 [M6 云端验收](evidence/M6-cloud-acceptance.md)）。
- **2026-12-30 云端造数最终结果**：第三次重跑（09:56 CST）因云上仍在旧 `b3afdc5` 上复现同一 C 步 lambda 崩溃；改用本地增量 bundle 把云上同步到 `2809470` 后第四次重跑成功（10:30 CST，stamp `261230022557`）：A `INC-20261230-2FF4FA` + `EV-20261230-CAB596` ZIP（24315 字节）、B `INC-20261230-34A1EE`（0/2 待审批）、C `INC-20261230-8F83A6` 自动回滚（1504ms / 3 次）+ close 恢复 + `EV-20261230-C54768` JSON；核对控制台 3/1/1/1、待审批 1、审计链 41 条 valid、入口 200 `v1-good`、临时覆盖/静默已清，无 Traceback。完整证据与截图见 [M6 云端验收](evidence/M6-cloud-acceptance.md)。
- **2026-12-29 云端造数两次失败的回归**：① 首跑 A 步 ack 后断言事故仍为 `open`，误报「告警恢复不应自动关单」→ 改为断言保持 `acknowledged`（`check_alert_recovery_keeps_acknowledged`，`b3afdc5`）；② 二次重跑 A/B/C 与 `[清理]` 均成功，但 C 末尾等待入口恢复的 lambda 把 `entry_info()` 三元组当单参数传入而 `TypeError`，导致 C 复盘/JSON 导出与 `final_verify` 未执行 → 抽出 `entry_ready()` 并加 `test_entry_ready_checks_status_and_version`，同时补 `tests/test_m6_demo_seed_e2e.py` 全链路回归。两次失败证据留档在本地 `.preview/m6-first-run-failed/` 与 `.preview/m6-second-run-failed/`（不进仓库）。
- 复盘 Markdown 修复：`app/services/postmortem.py::_run_step_sections` 原先在每个带样本的步骤后插入「验证样本：…」行，会截断 5.3 的 Markdown 表格；现改为先输出完整表格，再在表后以 `**验证样本：**` 列出每步样本（`- 步骤名：#1 HTTP 200 / 118ms / 通过`），完整样本仍在 `runs.json`。样例见 [POSTMORTEM_SAMPLE.md](POSTMORTEM_SAMPLE.md)。

---

## 10. 已知限制与注意

- **演示/测试环境专用**：`reset_demo.py` 不可逆清空；不要在有真实业务数据的库上运行。
- 演示账号固定密码只适合演示；公开演示前如需更严，可临时轮换（`--rotate`），但会改变 `deploy/demo_users.txt`。
- `demo_seed.py` 依赖真实 k3s/Alertmanager/Prometheus/entry；若这些组件异常，造数会失败并复位基线，不会留下半成品注入（`finally` 仍会 apply 基线，但半途创建的事故/计划可能残留，需 `demo_reset.sh --yes` 重来）。
- 造数期间约 6 分钟 Alertmanager 静默会压制 `HighLatency|ErrorRateHigh` 告警通知——仅演示/测试时段使用；`--skip-silence` 可用于无 AM 环境。
- 演示数据的时间戳为脚本运行时刻（UTC + CST 双显示）；回放中同一秒多条属正常（快速编排）。
- 30080 是只读行情演示入口，不是控制台；8080 才是控制台；安全组不要放行 30002/3306/6379/6443。
- 证据包体积随审计链增长（M5 云端样例 96 条回放时 JSON 约 580KB / ZIP 约 590KB；每次导出含整条审计链快照，故随历史增长）；导出非幂等（每次导出都会追加 `evidence.exported` 审计）。
- 后端未做速率限制/验证码等公网加固（当前靠单用户+强密码+会话+CSP+安全组）；公开演示前请知悉。

---

## 11. 文件清单

| 文件 | 说明 |
| --- | --- |
| `scripts/reset_demo.py`（app 容器内） | 清空业务表 + 重置审计状态行/自增 + Redis/MQ/演示服务清理；`--dry-run`/`--skip-*`。 |
| `scripts/demo_reset.sh`（宿主机） | 包装：`--yes` / `--clean-only` / `--seed-only` / `--skip-silence`；清空后调 `demo_seed.py`。 |
| `scripts/demo_seed.py`（宿主机） | 重建 A/B/C 三事故的真实链路；静默/冻结覆盖/基线复位/finally。 |
| `scripts/backup_mysql.sh` | 逻辑备份 + 校验 + SHA-256 + 600。 |
| `scripts/restore_mysql.sh` | 安全备份 → 停 → 导入 → 计数 → 清 Redis 去重 → 起 → 健康检查。 |
| `tests/test_m6_demo_reset.py` / `test_m6_demo_seed.py` / `test_m6_demo_seed_e2e.py` | 23 例自动化测试（合计：重置 9 + 造数 12 + 内存端到端 2）。 |
| `docs/M6-DEMO-PLAYBOOK.md` | 本文件。 |
| `docs/POSTMORTEM_SAMPLE.md` | 真实复盘 Markdown 导出样例（本地演示库事故）。 |
| `docs/portfolio/ONE-PAGER.md` / `RESUME-BULLETS.md` / `INTERVIEW-QA.md` | 求职作品包：一页纸 / 简历 bullet / 面试问答。 |
| `.github/workflows/tests.yml` | GitHub Actions：push/PR 跑 `pytest -q`（无外部服务依赖）。 |

关联：[README](../README.md) · [ROADMAP](ROADMAP.md) · [M4-EXECUTOR](M4-EXECUTOR.md) · [M5-REPLAY-POSTMORTEM](M5-REPLAY-POSTMORTEM.md) · [M5 云端验收](evidence/M5-cloud-acceptance.md) · [M6 云端验收](evidence/M6-cloud-acceptance.md) · [M4 上云故障复盘](M4-CLOUD-INCIDENT-REVIEW.md)。

---

*最后更新：2026-12-30（M6 云端验收通过：云上 `2809470`、`demo_reset.sh --yes` 第四次成功、A/B/C 就绪、审计链 41 条 valid、8 个主机证据与 16 张只读公网重放截图已归档，见 [M6 云端验收](evidence/M6-cloud-acceptance.md)；剩余：5–8 分钟演示视频、安全组收紧、`git tag v1.0`、简历定稿）。*