# M4 云端验收记录（2026-12-28）

> 验收对象：DutyFlow M4「真实执行器与验证回滚」——Compose 控制面 + k3s 执行面
> 云主机：`root@47.106.37.90`（私网 `10.0.2.1`，阿里云华南1 深圳，Rocky 9.8，4C8G，60G ESSD）
> 代码：`/opt/dutyflow`，验收时 HEAD `109ac6b`（M4 功能 `5a58a30` + 当天 6 个修复 + 文档）
> 控制台：http://47.106.37.90:8080　行情演示入口：http://47.106.37.90:30080
> 验收人：用户（云上实操、smoke、证据回传）＋ 助手（复核、无头 Edge 公网重放、文档）

---

## 1. 结论

**M4 云端验收通过。** 2026-12-28 当天，DutyFlow 在原有 Compose 控制面（MySQL / Redis / RabbitMQ / app / Nginx / notifier / Prometheus / Alertmanager / 演示版行情服务）之上，新增了单节点 k3s 执行面（`executor`、`market-entry`、`market-query-svc`）；四眼审批、交易时段冻结、K8s 回滚、Nginx 维护页、验证失败自动回滚、并发安全审计链均在云上真实跑通。

| 验收项 | 结果 | 证据 |
|---|---|---|
| 用户执行 `scripts/smoke_m4.py` | **10/10 通过，`M4 SMOKE PASSED`**（run=20261228070430，最终 audit entries=203） | `docs/evidence/M4-smoke.txt` |
| 用户执行 `scripts/m4_k8s_prepare.sh` 自检 | **PASS=16 FAIL=0**（k3s、导入镜像、rollout、RBAC 10 项、数据面端口） | `docs/evidence/M4-prepare.txt` |
| 助手无头 Edge 公网重放 | **20 张截图全通过，consoleIssues=[]**；失败请求仅 30080 维护期 2 个预期项 | `docs/evidence/ui/cloud-m4/`、`capture-report.json` |
| 公网独立复核（15:29 CST） | 8080 匿名 303/401、healthz/readyz 200；30080 200 JSON v1-good；30002/3306/6379/6443 公网不可达 | 见 §5 |
| 审计链 | 全程 `valid=true`；最终 entries=239，无断链 | `M4-smoke.txt` + 复核脚本 |
| K8s 执行面 | 3 个 Pod Running；`market-entry` 2/2；NodePort 30080 / 30002 | `M4-k8s-workloads.txt`、`M4-k8s-nodes.txt` |

当天实际发生的故障与修复（E1–E11）已单独整理在 [docs/M4-CLOUD-INCIDENT-REVIEW.md](../M4-CLOUD-INCIDENT-REVIEW.md)，本文 §8 只列摘要。

---

## 2. 云端架构与升级结果

### 2.1 运行拓扑（验收时）

```text
公网 :8080 ──> dutyflow-nginx（Compose，0.0.0.0:8080）──> dutyflow-app（控制台/API）
                  │
                  ├─ MySQL 8.0    10.0.2.1:3306（Compose，仅私网）
                  ├─ Redis 7      10.0.2.1:6379（Compose，会话/去重/执行器锁）
                  ├─ RabbitMQ     127.0.0.1:5672 / 15672（通知事件）
                  ├─ notifier     消费 dutyflow.events → notifications
                  ├─ Prometheus   127.0.0.1:9090 + Alertmanager 127.0.0.1:9093
                  └─ 演示版 market-query-svc 127.0.0.1:9102（Compose，控制面告警源）

公网 :30080 ──> k3s NodePort ──> market-entry（nginx + reloader，2/2）──> market-query-svc（k3s Pod，NodePort 30002 仅内网）
                                      ▲
executor（k3s Deployment，dutyflow-app:local）── 调 K8s API 滚动回滚 / 改 ConfigMap / 轮询外部入口
```

一句话：**Compose 负责控制台、数据、告警与审计；k3s 负责被执行的行情入口与执行器；两者通过私网 10.0.2.1 与 MySQL/Redis 协作。**

### 2.2 本次升级做了什么（M3 → M4）

1. 数据库备份：`/opt/dutyflow-backup/dutyflow-m3-*.sql`（mysqldump，升级前）；旧 `docs/evidence/M3-*` 移至 `/opt/dutyflow-backup/`。
2. 代码：由 `931597f` 升级到 `109ac6b`（`5a58a30` M4 功能 → `f8833cc` → `183d979` → `35fde73` → `3846d75` → `57e69f8` → `109ac6b`）。
3. `.env` 追加：`DUTYFLOW_DATA_BIND=10.0.2.1`、`EXECUTOR_POLL_SECONDS=2`、`EXECUTOR_LOCK_TTL_SECONDS=120`、`K8S_NAMESPACE=dutyflow`、`NGINX_NAMESPACE=dutyflow`、`NGINX_CONFIGMAP=market-entry-conf`、`K8S_REQUEST_TIMEOUT_SECONDS=10`；MySQL/Redis 改为只绑私网。
4. 迁移：`docker compose exec app python scripts/migrate.py` 只新增 `004_m4_executor.sql`（`runbook_run_steps`、`audit_chain_state` 回填、`runbook_runs` 执行列）。
5. k3s：`sudo bash scripts/m4_k3s_install.sh` 安装 `v1.37.4+k3s1`；`sudo bash scripts/m4_k8s_prepare.sh` 完成镜像导入（`docker save → k3s ctr import`）、Secret `dutyflow-runtime`、清单 apply、RBAC 10 项自检、30080/30002 自检。
6. 安全组入方向：新增 TCP **30080**（0.0.0.0/0）；未开放 30002、3306、6379、6443。
7. Nginx（控制台）与 k3s 入口分别监听 8080 / 30080；Compose 里 nginx 仍为控制台单入口。

### 2.3 验收时工作负载

| 位置 | 对象 | 状态 | 关键信息 |
|---|---|---|---|
| k3s 节点 | `izwz9ff69wiv5x403z7jg6z` | Ready / control-plane | v1.37.4+k3s1，10.0.2.1，containerd 2.3.8-k3s1 |
| k3s Pod | `executor-7b49b4c6c4-x4z8g` | 1/1 Running | 10.42.0.28，镜像 `dutyflow-app:local` |
| k3s Pod | `market-entry-79bf565f58-fdzw4` | 2/2 Running | 10.42.0.27，`nginx:1.27-alpine` + `reloader` |
| k3s Pod | `market-query-svc-7548864489-8df9j` | 1/1 Running | 10.42.0.34，`dutyflow-market-query-svc:local` |
| k3s Service | `market-entry` | NodePort | 80 → **30080**（公网放行） |
| k3s Service | `market-query-svc` | NodePort | 9102 → **30002**（仅内网探测） |
| Compose | `dutyflow-nginx` | Up (healthy) | 0.0.0.0:8080 |
| Compose | `dutyflow-app` / `notifier` | Up / Started | 内部 8000 |
| Compose | `dutyflow-mysql` / `dutyflow-redis` | Up (healthy) | 10.0.2.1:3306 / 10.0.2.1:6379 |
| Compose | `dutyflow-rabbitmq` / `prometheus` / `alertmanager` / 演示 `market-query-svc` | Up | 127.0.0.1:5672/15672、9090、9093、9102 |

---

## 3. 用户验收记录（云上实操）

用户按升级指引在 ECS 上完成：备份 → 代码同步（含增量 bundle 两次：`3846d75→109ac6b`；期间遇到 git 443 超时，见复盘 E6）→ `.env` 配置 → Compose 重建 → k3s 安装 → prepare → smoke → 证据回传。

### 3.1 `m4_k8s_prepare.sh`（`M4-prepare.txt`）

- 自检汇总：**`PASS=16 FAIL=0`**；
- k3s 节点 Ready；3 个 Pod Running；NodePort 30080/30002 存在；executor 与 market-entry 的 can-i 10 项全部符合预期（可 patch deployments / configmap、可读 secrets 为 no、跨 ns 为 no 等）；
- executor 内探测 MySQL/Redis（10.0.2.1:3306 / 6379）连通；本机 30080 与公网入口自检 200。

### 3.2 `smoke_m4.py`（`M4-smoke.txt`，run=20261228070430，15:04 CST）

| 步骤 | 内容 | 结果 |
|---|---|---|
| 1/10 | healthz/readyz + 匿名拦截 | readyz ok（redis），匿名 303/401 |
| 2/10 | 登录 4 账号 + k3s 基线 | 4 预案、v1-good、entry 200 |
| 3/10 | 管理员写 `force_open` 覆盖 | 冻结窗口临时打开（2026-12-28） |
| 4/10 | 注入 `v2-bad-20261228070430`（1500ms）+ 流量 | 真实告警 → 事故 **INC-20261228-5F1753（id=12）**，32 ok / 0 err |
| 5/10 | 回滚计划 → 四眼审批 → 并发 execute（一胜一 409）→ 执行器执行 | **RB-20261228-F70360 succeeded**：Deployment rev **14→15**（v2-bad → v1-good），回滚步骤 skipped |
| 6/10 | 校验回滚、run 页、审计/时间线、告警恢复 | `/quote` 1ms；Deployment v1-good；告警 resolved 但事故保持 open；audit valid（entries=183） |
| 7/10 | 故障演练：v3-bad 再 v4-bad → 验证失败 → 自动回滚（503 维护页） | 事故 v3=`INC-20261228-9F8567`(id=13)、v4=`INC-20261228-8FD3C6`(id=14)；**RB-20261228-77ECB9 rolled_back**：验证失败「响应耗时 1503ms 超过阈值 800ms（共尝试 3 次）」；维护页 503（v3-bad）；audit entries=194 |
| 8/10 | 恢复基线 + `close-maintenance-page` | entry 200；`/quote` 2ms；**RB-20261228-35507C succeeded** |
| 9/10 | executor ServiceAccount RBAC 抽检 | secrets denied、pods list ok、deployments patch ok、configmap scoped、cross-ns denied |
| 10/10 | 清覆盖、登出、旧 cookie 重放、最终审计校验 | 覆盖清除（非交易时段·可执行）；旧 cookie 被拒；**audit valid entries=203**；traffic ok=427 err=15；cleanup 复位基线 v1-good、entry normal |

`M4 SMOKE PASSED`。

### 3.3 执行器 / Nginx reloader 日志（`M4-executor.log`、`M4-reloader.log`）

- executor 07:03:53 启动（`poll=2.0s lock_backend=redis`）；F70360 claimed 07:05:09 → succeeded 07:05:15；77ECB9 claimed 07:06:51 → rolled_back 07:07:04；35507C claimed 07:07:14 → succeeded 07:07:16。
- reloader 07:03:52 `normal`；07:07:06 `maintenance`（reloaded=True）；07:07:16 `normal`（reloaded=True）——与 smoke 的 503→200 时间线一致。

---

## 4. 助手自动化重放（无头 Edge，公网 47.106.37.90）

时间：2026-12-28 15:22–15:23 CST（07:22–07:23 UTC）。工具：无头 Edge + CDP（`.preview/capture-m4-cloud.mjs`，脚本不进仓库），截图目录 `docs/evidence/ui/cloud-m4/`，结构化数据 `capture-report.json`。

### 4.1 重放的业务动作

在真实事故 **INC-20261228-8FD3C6（id=14，v4-bad 演练事故）** 上，用 UI 走一遍**与 smoke 不同**的维护页闭环：

1. `oncall` 登录 → 打开事故 14 → 生成 `open-maintenance-page` 计划 **RB-20261228-2A7479（run 12）**（dry-run 快照：SHA-256 `4f209a0fc2edb…`）；
2. 提交四眼审批 → 0/2 → `approver1` 登录审批（1/2）→ `approver2` 登录审批（2/2 通过）；
3. `oncall` 请求执行 → 执行器异步领取：打开维护页（ConfigMap patch + reloader 轮询）→ 验证 `/healthz` 200、`/` 503；
4. 公网 30080 验证 503 维护页（桌面 1440 / 移动 390）；
5. `oncall` 生成 `close-maintenance-page` 计划 **RB-20261228-93BA69（run 13）** → 双人审批 → 执行 → 入口恢复 200 JSON（v1-good）；
6. 回事故页复核：4 条计划、33 条时间线、31 条事故存证；控制台 14 条事故、冻结窗口仍为「非交易时段 · 可执行」、审计徽标「校验通过」。

### 4.2 截图与断言（20 张）

| # | 截图 | 页面 / 动作 | 关键断言（capture-report.json） |
|---|---|---|---|
| 01 | `cloud-m4-01-login.png` | 登录页（匿名访问 / → /login） | 标题「值班控制台登录 · DutyFlow」；`app.css?v=9`；页脚仍为 M3 文案，见 §9 遗留 |
| 02 | `cloud-m4-02-console.png` | 控制台（oncall） | 统计 `[14, 11, 1, 2]`、14 行事故、15s 同步提示、冻结徽标「非交易时段 · 可执行」、审计链校验通过 |
| 03 | `cloud-m4-03-console-mobile.png` | 控制台 390px | `scrollW=clientW=390`，无横向溢出，14 行卡片化 |
| 04 | `cloud-m4-04-run-rollback-succeeded.png` | smoke 真实回滚 run（F70360） | 状态「已完成」、验证通过、6 步（5 成功 + 1 skipped）、执行者 `executor:dutyflow` |
| 05 | `cloud-m4-05-run-rollback-rolled-back.png` | smoke 自动回滚 run（77ECB9） | 状态「已回滚止损」、验证未通过、6 步（`/quote` 失败；验证失败时打开 Nginx 维护页成功）、失败原因「1503ms 超过阈值 800ms（共尝试 3 次）」 |
| 06 | `cloud-m4-06-runbooks.png` | 处置预案库 | 4 张 Runbook 卡片；最近计划 11 行；窗口条「非交易时段 · 可执行」 |
| 07 | `cloud-m4-07-open-maintenance-planned.png` | 新计划 RB-20261228-2A7479（事故 14） | 状态「已生成计划 / 待提交」；表单 `POST /runbook-runs/12/request-approval`；auditRows=1 / timeline=1 |
| 08 | `cloud-m4-08-open-maintenance-pending.png` | 提交审批后 0/2 | 「待审批」，0/2，窗口截止 07:52:33 UTC；发起人不能自审（closed 文案）；auditRows=2 / timeline=2 |
| 09 | `cloud-m4-09-approvals-approver-pending.png` | approver1 审批队列 | 统计 `[1,0,0,10]`；1 张待审批卡；历史 10 行；无管理员覆盖表单；冻结徽标「非交易时段 · 可执行」 |
| 10 | `cloud-m4-10-approvals-mobile.png` | 审批队列 390px | `scrollW=clientW=390`；待审批卡 1；历史卡片换行正常 |
| 11 | `cloud-m4-11-open-maintenance-1of2.png` | approver1 投票后 1/2 | 「已通过 1/2，还需 1 名」；当前账号已完成投票（closed 文案）；auditRows=3 / timeline=3 |
| 12 | `cloud-m4-12-approvals-admin.png` | admin 审批队列 | 统计 `[1,0,0,10]`；出现「设置人工覆盖」表单（仅管理员）；待审批卡显示 approver1 的 1/2 票与审批意见 |
| 13 | `cloud-m4-13-open-maintenance-approved.png` | approver2 视角·已通过 2/2 | 状态「已通过」；审批人无执行权限（closed「当前角色无执行请求权限…」）；auditRows=4 / timeline=4 |
| 14 | `cloud-m4-14-open-maintenance-executing.png` | oncall 请求执行后（待执行） | 状态「已请求执行 / 待执行」；实时刷新标记 `live=true`、`watchUrl=/api/v1/runbook-runs/12`；每 3 秒自动刷新；auditRows=5 / timeline=5 |
| 15 | `cloud-m4-15-open-maintenance-succeeded.png` | 打开维护页执行完成 | 状态「已完成」、验证通过；5 步（4 成功 + 1 skipped 关闭维护页恢复转发）；07:23:02→07:23:04；auditRows=7 / timeline=7 |
| 16 | `cloud-m4-16-entry-maintenance-503.png` | 公网 30080 维护页（1440） | HTTP 503、`text/html`；标题「服务维护中 · DutyFlow」；维护页文案与 `ALERT → … → EVIDENCE` 链路；`scrollW=clientW=1440` |
| 17 | `cloud-m4-17-entry-maintenance-mobile.png` | 公网 30080 维护页（390） | 503 维护页自适应；`scrollW=clientW=390` |
| 18 | `cloud-m4-18-close-maintenance-succeeded.png` | 关闭维护页 run（RB-20261228-93BA69） | 状态「已完成」、验证通过；6 步（5 成功 + 1 skipped）；07:23:36→07:23:38 |
| 19 | `cloud-m4-19-entry-restored-200.png` | 公网 30080 恢复后 | HTTP 200、`application/json`、`version=v1-good`（缓存穿透重截，见注） |
| 20 | `cloud-m4-20-incident-detail.png` | 事故 14 详情 | 4 条计划（93BA69 已完成 / 2A7479 已完成 / 35507C 已完成 / 77ECB9 已回滚止损）；timeline=33；auditRows=31；4 张 Runbook 卡 |

说明：

- `failedRequests` 仅 6 条：`http://47.106.37.90:30080/` 与 `/favicon.ico` 各 3 次，均为维护期 503 的预期导航请求；`consoleIssues=[]`。
- 截图 19：30080 响应未带 `Cache-Control`，首次导航复用了旧的 503 页面（bfcache/缓存，166502 字节，与 16 同）；用全新 Edge profile + `?from=cloud-m4-restored` 重截得到 v1-good JSON（10763 字节）。`capture-report.json` 的 `checks.entryPage` 已更新为重截结果，旧值留档在 `entryPageOriginalStaleCache`。
- 30080 是 k3s 行情演示入口（NodePort → market-entry → market-query-svc），正常模式根路径返回 JSON，维护模式返回 503 维护页；**8080 才是 DutyFlow 控制台**。

### 4.3 与 smoke 的互补关系

| 维度 | smoke_m4.py（15:04） | 助手 UI 重放（15:22） |
|---|---|---|
| 入口 | 控制台 API + kubectl 注入版本 | 真实浏览器 UI 操作（登录/生成/审批/执行） |
| 打开的预案 | `rollback-market-query`（smoke 9/10） | `open-maintenance-page` + `close-maintenance-page` |
| 事故 | 12（真实告警）、13/14（演练） | 14（复用演练事故） |
| run | 9、10、11 | 12、13 |
| 503 维护页 | 脚本探测入口 | 桌面 + 移动端截图 |
| 角色 | 复用会话 API | 4 个账号分别登录，权限/审批 UI 逐角色验证 |

---

## 5. 公网独立复核（15:29 CST，非验收脚本）

| 探测 | 结果 |
|---|---|
| `http://47.106.37.90:8080/`（匿名） | 303 → `http://47.106.37.90:8080/login` |
| `http://47.106.37.90:8080/api/v1/incidents`（匿名） | 401 |
| `http://47.106.37.90:8080/healthz` / `readyz` | 200（readyz：database ok、dedupe ok、redis） |
| `http://47.106.37.90:8080/static/app.css` | 200 |
| `http://47.106.37.90:30080/` | 200，`application/json`，`version=v1-good` |
| `http://47.106.37.90:30080/healthz`、`/quote` | 200 |
| `http://47.106.37.90:30002/`（NodePort 内网端口，从公网） | 000（不可达） |
| `47.106.37.90:3306` / `:6379` / `:6443` | 000（不可达） |

审计链：`valid=true`，entries=**239**（验收后新增 36 条：UI 重放 run 12/13 的 7+7 条计划存证、告警恢复、登录/登出、冻结覆盖清除等）。

---

## 6. 证据清单

### 6.1 用户采集并回传（`docs/evidence/`，11 个）

| 文件 | 大小 | 内容 |
|---|---|---|
| `M4-smoke.txt` | 2073 B | smoke_m4 10 步输出，`M4 SMOKE PASSED` |
| `M4-prepare.txt` | 12087 B | k3s prepare 完整输出，`PASS=16 FAIL=0` |
| `M4-compose.ps.txt` | 1878 B | 9 个 Compose 服务与端口绑定 |
| `M4-k8s-nodes.txt` | 382 B | k3s 节点 Ready |
| `M4-k8s-workloads.txt` | 1493 B | 3 Pod、2 Service、3 Deployment |
| `M4-executor.log` | 975 B | 执行器 claim/finish 三次 run |
| `M4-reloader.log` | 569 B | Nginx reloader normal→maintenance→normal |
| `M4-app.log` | 11695 B | 应用日志（100 行，无 traceback） |
| `M4-healthz.json` / `M4-readyz.json` | 64 / 118 B | 存活 / 就绪（redis 去重） |
| `M4-entry-status.txt` | 33 B | `local_30080=200`、`public_30080=200` |

### 6.2 助手采集（`docs/evidence/ui/cloud-m4/`）

- 20 张 PNG（见 §4.2）；`capture-report.json`（base/entry、20 张截图元数据、9 项 replay steps、25 组 checks、consoleIssues、failedRequests、notes）。

### 6.3 代码与文档

- 提交：`5a58a30`（M4 执行器/回滚/审计/UI，12-25）、`f8833cc`、`183d979`、`35fde73`、`3846d75`、`57e69f8`、`109ac6b`（12-28，云上验收版本）；`61adc18`（12-28 文案修复，**未上云**，见 §9）。
- 文档：`docs/M4-EXECUTOR.md`、`docs/M4-K3S-INSTALL.md`、`docs/M4-CLOUD-INCIDENT-REVIEW.md`（当天故障复盘）、`docs/evidence/M3-cloud-acceptance.md`（上一里程碑）。

---

## 7. 最终状态快照（15:29 CST）

- 代码：`/opt/dutyflow` HEAD `109ac6b`；工作区干净；`/opt/dutyflow-backup/` 保存 M3 备份与旧证据。
- 事故：14 条（open 11、acknowledged 1、resolved 2）。
- 计划（run 1–13）：succeeded 4（9、11、12、13）；rolled_back 2（8、10）；expired 4（1、5、6、7）；planned 1（4）；rejected 2（2、3）。其中 run 9–13 为 12-28 云验收当天产生：9（smoke 真实回滚）、10（smoke 自动回滚）、11（smoke 关闭维护页）、12（UI 重放打开维护页）、13（UI 重放关闭维护页）。
- 审计链：valid=true，entries=239。
- 冻结窗口：2026-12-28 非交易时段，`frozen=false`，无人工覆盖（override_mode=null）。
- 入口：30080 → v1-good JSON，entry normal；控制台 8080 正常。
- K8s：3 Pod Running；executor 日志无报错；reloader 当前 normal。
- 告警：基线恢复后演练事故 13/14 仍为 open（设计如此：告警恢复不自动关单，需值班员确认恢复时间线）；cleanup 已把市场入口与版本复位到 v1-good。

> 注：run 4（12-25 M3 验收时创建的 `open-maintenance-page` 计划）为 planned 未提交；run 2/3 为 12-25 管理员/审批人演示的驳回记录；均为真实台账，未清理。

---

## 8. 当天故障与修复（摘要，详见复盘文档）

| 编号 | 现象 | 根因 | 修复 |
|---|---|---|---|
| E1 | `kubectl: command not found` / prepare 找不到 k3s | sudo secure_path 缺 `/usr/local/bin`；k3s/kubectl 在该目录 | `f8833cc`：脚本与 smoke 补 PATH；installer 兜底 `ln -sf /usr/local/bin/k3s /usr/local/bin/kubectl` |
| E2 | prepare 自检 `PASS=15 FAIL=1` | NodePort 刚 rollout 瞬时 000/503；`can-i` 输出带 Warning 前缀行 | `3846d75`：HTTP 探针重试 5×2s；can-i 取末行 |
| E3 | smoke 计划 API 422 `body.runbook_name Field required` | 路径已带 runbook 名，接口仍要求空 JSON body 带字段 | `183d979`：删 `PlanRequest`，`create_plan` 无 body；+1 测试 |
| E4 | run 卡在 `execution_requested`，页面永远「待执行」；随后窗口超时变 expired | worker 复用长事务，MySQL REPEATABLE READ 读视图冻结，看不到新提交的 run | `35fde73`：非 SQLite 设 READ COMMITTED；空闲/异常后 rollback；+6 测试 |
| E5 | 回滚 run 失败：`K8s api_error: ... 500 Internal Server Error` | K8s 模型 `to_dict()` 输出 snake_case+null，strategic-merge-patch 被 API server 拒绝；错误只显示裸 500 | `57e69f8`：`_to_dict` 用 `sanitize_for_serialization`；错误透出 `Status.message`；+5 测试 |
| E6 | `git fetch` HTTP/2 stream / 443 超时，随后 `Already up to date` 但 HEAD 没动 | 网络抖动 + FETCH_HEAD 仍旧 | 改 `http.version=HTTP/1.1` + `git log -1` 校验；仍失败用增量 bundle |
| E7 | `curl: (56) Recv failure: Connection reset by peer` / 000 | app/nginx 重建瞬间连接被重置 | 重试即可，非缺陷 |
| E8 | `kubectl logs --previous` BadRequest | Pod 无上一次容器 | 看当前日志即可 |
| E9 | 30080 恢复后截图仍显示 503 | 响应无 Cache-Control，Edge 复用旧页面 | 新 profile + 查询串缓存穿透重截；`entryPage` 更新 |
| E10 | 登录页/文案仍写 M3 | M3 文案未随 M4 更新 | `61adc18`：登录页 5 段证据链 + M4 文案；事故/预案页 note-foot；测试 141 passed |
| E11 | 云上 `git merge` 被未跟踪的 `docs/evidence/*` 挡住 | 验收生成文件未跟踪会与远端同名文件冲突 | merge 前 `mv` 到 `/opt/dutyflow-backup/` |

**产品缺陷 2 个**（E4 读视图、E5 K8s 序列化），其余为环境/流程/文档问题；6 个修复提交 + 1 个文案提交，测试 129 → **141 passed**。

---

## 9. 遗留与注意

1. **云上未重建 app**：`61adc18`（登录页 M4 文案、事故/预案页 note-foot）只在本地提交并推送，云上仍是 `109ac6b`；需 `git -c http.version=HTTP/1.1 fetch ... && git merge --ff-only FETCH_HEAD` 后 `docker compose up -d --build --force-recreate app && docker compose restart nginx`，再访 `/login` 验证页脚 M4 + 5 段证据链。截图 01 是 `109ac6b` 的登录页（M3 文案）。
2. **安全组收紧**：SSH(22) 仍对 0.0.0.0/0 开放、HTTP(80) 仍在（未使用）；`30002/3306/6379/6443` 公网不可达（已探）。改 SSH 前先另开一个 SSH 会话验证；RDP 已删。
3. **30080 响应无 Cache-Control**：仅演示入口，重截已绕过；非产品缺陷，未改 Nginx。
4. **台账保留**：演练事故 13/14 仍 open，属于「告警恢复不自动关单」的真实记录；run 2/3（驳回）、4（planned）、5/6/7/1（expired）、8/10（rolled_back）保留；不要清理演示库。
5. **演示凭据**：`opsadmin` 管理员密码与 `oncall / approver1 / approver2` 固定演示密码只保存在服务器 `/opt/dutyflow/deploy/demo_users.txt`（600）与本地 `deploy/demo_users.txt`，不写入仓库与文档。
6. **ECS 到期**：2027-01-23；M5/M6 与 2 月作品包需续费或迁移。
7. **k3s 单节点**：无高可用；executor 单副本 Recreate；验证失败自动回滚依赖 rollback 步骤自身再次调 K8s/Nginx——已由演练验证，但不是生产级事务保证。

---

## 10. 回滚

- 代码回滚：`git checkout 931597f`（M3）后 `docker compose up -d --build --force-recreate app nginx notifier market-query-svc prometheus alertmanager`；此时 MySQL 已迁移 004（仅新增表/列，M3 代码不读取，兼容）；k3s 侧可 `sudo systemctl stop k3s` 停执行面，控制台不受影响。
- 数据回滚：仅在必要时使用升级前的 `/opt/dutyflow-backup/dutyflow-m3-*.sql`（会丢失 M4 期间产生的事故/审计）；不建议。
- 验收证据：`/opt/dutyflow-backup/M4-*` 为云上采集副本，本地 `docs/evidence/` 为最终归档。

---

*记录人：助手（lead）；云上实操：用户。最后更新：2026-12-28 15:40 CST。*
