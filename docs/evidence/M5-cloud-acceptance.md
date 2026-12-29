# M5 云端验收记录（2026-12-29）

> 验收对象：DutyFlow M5「事故回放、人工复盘与证据包」——在 M4 的 Compose 控制面 + k3s 执行面之上，不改架构、不加服务
> 云主机：`root@47.106.37.90`（私网 `10.0.2.1`，阿里云华南1 深圳，Rocky 9.8，4C8G，60G ESSD）
> 代码：`/opt/dutyflow`，验收时 HEAD `a3e0865`（M5 功能提交 `a3e0865`；M5 范围内无后续修复提交）
> 控制台：http://47.106.37.90:8080　行情演示入口：http://47.106.37.90:30080
> 验收人：用户（云上实操、smoke、证据采集）＋ 助手（复核、无头 Edge 公网重放、文档）

---

## 1. 结论

**M5 云端验收通过。** 2026-12-29 上午，在 M4 云端验收版本（`109ac6b`，2026-12-28）基础上完成 M4 → M5 升级：数据库备份 → 同步代码到 `a3e0865` → 仅重建 `app` 并重启 `nginx` → 迁移 `005` → `smoke_m5.py` 10/10 通过 → 公网 UI 重放 13 张截图（含一次**真实复盘编辑**与 `postmortem.updated` 审计 +1）→ 公网独立复核。事故回放、人工复盘、证据包（JSON/ZIP + manifest 哈希 + 导出时整链校验）均在云上真实数据上跑通；M5 不触发 K8s/Nginx 动作、不新增 run、不改架构。

| 验收项 | 结果 | 证据 |
|---|---|---|
| 迁移 005 | `005_m5_postmortem.sql` applied；新增 `incident_postmortems`、`evidence_exports`（M5 无其他 schema 变更） | `M5-smoke.txt`、`M5-app.log` |
| 用户执行 `scripts/smoke_m5.py` | **10/10 通过，`M5 SMOKE PASSED`**（事故 INC-20261228-8FD3C6 #14；回放 90 条 = 叙事 59 + 审计 31；补齐复盘；JSON `EV-20261229-EAB34A` / ZIP `EV-20261229-4DF870` 导出并校验；最终 audit valid entries=247） | `docs/evidence/M5-smoke.txt` |
| 助手无头 Edge 公网重放 | **13 张截图全部通过，consoleIssues=[]**；`failedRequests` 仅 1 条——登出后匿名探测 `/api/v1/incidents/14/replay` 的预期 401 | `docs/evidence/ui/cloud-m5/`、`capture-report.json` |
| 真实复盘编辑 | 追加第 4 条改进项并保存：`postmortem.updated` 审计 **+1**（整链 259→260、本事故 34→35）；页面 notice 与审计一致 | `cloud-m5-09-postmortem-saved.png`、`capture-report.json` |
| 只读/越权边界 | `approver2` 复盘页无表单、只读提示；仍可查看证据包；登出后 `/replay` 303、replay API 401 | `cloud-m5-10`、`cloud-m5-12`、`guard` |
| 公网独立复核（10:28–10:30 CST） | 8080 匿名页面 303→`/login`、API 401、healthz/readyz 200；30080 200 JSON `v1-good`；30002/3306/6379/6443 无应用层响应 | 见 §5 |
| 审计链 | 全程 `valid=true`；smoke 结束 entries=247，采集后 262，10:28 复核 **264** 条 | `M5-smoke.txt` + 复核探针 |

与 M4 的关系：M4 的 3 个工作负载（`executor`、`market-entry`、`market-query-svc`）、9 个 Compose 服务、安全组、`.env` 均未改动；M5 只在 `app` 镜像内新增回放/复盘/证据模块，并新增 2 张表。M4 验收记录见 [M4-cloud-acceptance.md](M4-cloud-acceptance.md)。

---

## 2. 云端架构与升级结果

### 2.1 运行拓扑（与 M4 相同，M5 未改）

```text
公网 :8080 ──> dutyflow-nginx（Compose，0.0.0.0:8080）──> dutyflow-app（控制台/API；M5 回放/复盘/证据模块）
                  │
                  ├─ MySQL 8.0    10.0.2.1:3306（Compose，仅私网；M5 新增 2 表）
                  ├─ Redis 7      10.0.2.1:6379（Compose，会话/去重/执行器锁）
                  ├─ RabbitMQ     127.0.0.1:5672 / 15672（通知事件；M5 未使用）
                  ├─ notifier     消费 dutyflow.events → notifications
                  ├─ Prometheus   127.0.0.1:9090 + Alertmanager 127.0.0.1:9093
                  └─ 演示版 market-query-svc 127.0.0.1:9102（Compose，控制面告警源）

公网 :30080 ──> k3s NodePort ──> market-entry（nginx + reloader，2/2）──> market-query-svc（k3s Pod，NodePort 30002 仅内网）
                                      ▲
executor（k3s Deployment，dutyflow-app:local）── 调 K8s API 滚动回滚 / 改 ConfigMap / 轮询外部入口（M5 未触发）
```

一句话：**M5 是纯控制面/数据面的增量**——回放、复盘、证据包都在 `app` 内同步读写 MySQL；k3s、Nginx 入口、数据面、观测栈保持 M4 验收状态。

### 2.2 本次升级做了什么（M4 → M5）

1. **数据库备份**：`/opt/dutyflow-backup/dutyflow-m4-20261229-1000.sql`（323 KB；`grep -c '^CREATE TABLE'` = 12；`-- Dump completed on 2026-12-29 2:00:32`，容器 UTC 即 10:00:32 CST；`SHOW FULL PROCESSLIST` 无残留 dump 连接）。
2. **旧证据挪走**：M4 验收留在云上 `docs/evidence/` 的未跟踪 `M4-*` 文件（7 个）先移到 `/opt/dutyflow-backup/`，避免 `git merge` 被未跟踪文件挡住。
3. **代码同步**：`git -c http.version=HTTP/1.1 fetch https://github.com/2088194197-boop/dutyflow.git main && git merge --ff-only FETCH_HEAD`，由 `109ac6b` 升级到 **`a3e0865`**（包含 `61adc18` 登录页/文案、`c66419c` M4 验收文档与 `a3e0865` M5 功能）。
4. **重建 `app`**：`docker compose up -d --build app`；随后 `docker compose restart nginx` 重新解析 upstream（M4 已有教训：不重启 nginx 会 502）。未重建 mysql/redis/rabbitmq/notifier/prometheus/alertmanager/演示版行情服务。
5. **迁移**：`docker compose exec app python scripts/migrate.py`，仅应用 `005_m5_postmortem.sql`（`incident_postmortems`、`evidence_exports`）；001–004 已在此前应用。
6. **未改项**：k3s 清单/镜像、`.env` 环境变量、安全组入方向规则、端口暴露均未变化；M5 无新服务、无新端口、无新环境变量。
7. **未跑** `smoke_m3.py` / `smoke_m4.py`：M5 验收不触发执行器，不新增 run，不写执行台账；`smoke_m5.py` 可重复运行。

### 2.3 验收时服务状态

- Compose 9 服务：`mysql`（10.0.2.1:3306）、`redis`（10.0.2.1:6379）、`nginx`（0.0.0.0:8080）、`app`、`notifier`、`rabbitmq`（127.0.0.1:5672/15672）、`prometheus`（127.0.0.1:9090）、`alertmanager`（127.0.0.1:9093）、演示版 `market-query-svc`（127.0.0.1:9102）。
- k3s 执行面 3 工作负载（`executor`、`market-entry` 2/2、`market-query-svc`）保持 M4 验收时 Running；M5 期间未重启、未触发执行。
- 健康检查：`/healthz` 200；`/readyz` 200（`database=ok`、`dedupe=ok`、`dedupe_backend=redis`）。

---

## 3. 用户验收记录（云上实操）

### 3.1 升级与迁移

用户按升级指引在 ECS 上完成：备份（`mysqldump --single-transaction`）→ 挪旧证据 → `fetch/merge` 到 `a3e0865` → `up -d --build app` → `restart nginx` → `migrate.py`（005 applied）→ `smoke_m5.py` → 证据采集。

升级过程中备份命令曾一次粘贴两行：`mysqldump` 实际已写完（`Dump completed`、12 张表），`mv` 行只是回显未执行；复核 `ps` 无残留、`tail -3` 与 `grep -c` 均正常后确认备份有效，未重跑（见 §8）。

### 3.2 `smoke_m5.py`（`M5-smoke.txt`，约 10:15 CST / 02:15 UTC）

`smoke_m5.py` 10 步（仅标准库；不触发 K8s/Nginx）：

| 步骤 | 内容 | 云端结果 |
|---|---|---|
| 1/10 | healthz/readyz + 匿名拦截（`/replay`、回放页 303；replay / postmortem.md / evidence API 401） | 通过 |
| 2/10 | 管理员 + 演示账号登录；自动挑选最新且含执行步骤的事故 | 选中 **INC-20261228-8FD3C6（#14）** |
| 3/10 | 回放 API：分层/计数/排序/UTC-CST 差 8h/`audit.valid`/链尾；只读不追加审计 | 通过（回放 **90 条 = 叙事 59 + 审计 31**） |
| 4/10 | 回放页（6 个层 chip、无 `data-watch-url`、免责声明、只读提示）、`/replay` 台账、事故页入口、`postmortem.md` 8 章节 + 下载头 | 通过 |
| 5/10 | `approver2` 只读：无 `postmortem-form`/`pm-input`；PUT 403；表单 303 `forbidden_role`；无越权改动 | 通过 |
| 6/10 | `oncall` 保存复盘：422 校验 → 5 字段补齐 → 审计 +1 → 幂等 → 表单 POST 303 `postmortem_saved` → Markdown 完整 | 通过（复盘补齐；`postmortem.updated` +1） |
| 7/10 | 证据 JSON：7 文件逐项 SHA-256、`bundle_sha256`、`manifest_sha256`、`audit_valid_at_export`；导出记录 + `evidence.exported` 审计 | 通过；**`EV-20261229-EAB34A`**（JSON，595,645 B） |
| 8/10 | 证据 ZIP：8 项（7 文件 + `manifest.json`）、哈希重算、manifest 与审计一致、`export_no` 独立、审计 +1 | 通过；**`EV-20261229-4DF870`**（ZIP，601,283 B） |
| 9/10 | `format=xml` → 422；缺失事故 → 404 | 通过 |
| 10/10 | 登出 + 旧 cookie 重放拦截 + 最终审计校验 | 通过；**audit valid entries=247** |

`M5 SMOKE PASSED`。

说明：smoke 在事故 14 上补齐复盘并做 2 次导出，使该事故审计从 31 增至 34（`postmortem.updated` 1 + `evidence.exported` 2），回放从 90 条（59+31）变为 96 条（62+34）；治理层 4 条 = 事故 14 时间窗内既有的 1 条冻结覆盖清理（`config.change_window_clear`，2026-12-28 07:07:18 UTC，M4 验收 smoke 收尾时产生，落在事故 14 窗口内）+ 复盘更新 1 + 导出 2。

### 3.3 云端证据采集（`M5-*`，5 个文件）

用户在云上采集（`/opt/dutyflow/docs/evidence/`）：

- `M5-smoke.txt`（2.0 KB）：`smoke_m5.py` 10 步输出，`M5 SMOKE PASSED`；
- `M5-compose.ps.txt`（1.9 KB）：`docker compose ps`；
- `M5-healthz.json`（64 B）、`M5-readyz.json`（118 B）：存活/就绪；
- `M5-app.log`（7.3 KB）：`docker compose logs --tail=80 app`。

回传本地命令：`scp "root@47.106.37.90:/opt/dutyflow/docs/evidence/M5-*" "D:\dsh\dutyflow\docs\evidence\"`（已于 2026-12-29 10:37 CST 回传；归档状态见 §6.1）。

---

## 4. 助手自动化重放（无头 Edge，公网 47.106.37.90）

时间：2026-12-29 10:15–10:26 CST（02:15–02:26 UTC）。工具：无头 Edge + CDP（`.preview/capture-m5-cloud.mjs`，脚本不进仓库）；截图目录 `docs/evidence/ui/cloud-m5/`，结构化数据 `capture-report.json`。

### 4.1 重放的业务动作

在真实演练事故 **INC-20261228-8FD3C6（id=14，已含 4 份处置计划与 31 条时间线）** 上，用 UI 走一遍 M5 全链路：

1. 匿名访问 `/login`：核对 M5 文案、`app.css?v=10`、5 行证据链（ALERT / INCIDENT / RUNBOOK / EXECUTION / EVIDENCE）与页脚 M5；
2. `opsadmin` 登录 → 控制台（14 条事故、统计 `[14,11,1,2]`、审计链 259 条、导航 5 项、**交易时段冻结中**）→ 复盘台账 `/replay`（14 行；事故 14 已完成 + 2 次导出 `EV-20261229-4DF870`；其余 13 行未填写/未导出）→ 事故 14 详情（「回放与复盘」入口、4 份计划、时间线 31 条、存证 24 条）；
3. 回放页（只读提示「回放是记录重放，不是重新执行」）：默认「全部」= 62 条叙事（事件 3 / 审批 20 / 执行 35 / 治理 4；审计 34 条单列，避免哈希明细淹没处置叙事）；点击「提交四眼审批」进入逐步回放：**4 / 62**、当前项高亮、前 3 条已回放、页脚「已回放至第 4 / 62 步 · 共 96 条记录（含审计层）」；切到「审计」层：34 条、仅审计 chip 激活、note/页脚随层变化；切回「全部」；
4. 复盘面板（复盘已完成；4 份计划：`77ECB9` 已回滚止损 + `35507C`/`2A7479`/`93BA69` 已完成；12 条验证/回滚证据；5 个字段回显）→ **真实编辑**：在 `改进项` 追加第 4 条「4) 为维护页切换补充预发演练与值班速查，缩短故障确认路径。」（65→96 字符）→ 保存 → notice「复盘已保存…并追加 postmortem.updated 审计…」；证据面板同步从 **259/34/#0259** 变为 **260/35/#0260**，回放变为叙事 63 / 审计 35；
5. 证据包面板：整链校验通过；2 次导出 `EV-20261229-4DF870`（ZIP，587.2 KiB）与 `EV-20261229-EAB34A`（JSON，581.7 KiB）；7 文件清单；导出 ZIP/JSON 表单（真实下载入口）；提示「每次导出都会追加一条 evidence.exported 审计」；
6. 退出 → `approver2` 登录 → 复盘只读（无表单、无 `.pm-input`；提示「当前角色只读查看；保存复盘需要值班员或管理员。」；5 字段只读，含新增第 4 条；4 份计划、12 条证据）；证据包仍可见且可导出；此时整链 262 条、本事故 35 条；
7. 移动端 390px：复盘台账（14 行卡片化、5 项底部导航、390/390 无横向溢出）、回放页（chips、控制条、63/63 进度、当前项完整可见）、证据包（262/35/#0262、2 次导出、7 文件）；
8. 登出后匿名探测：`/replay` → 303 `/login?next=%2Freplay`；`/api/v1/incidents/14/replay` → 401。

### 4.2 截图与断言（13 张）

| # | 截图 | 页面 / 动作 | 关键断言（`capture-report.json`） |
|---|---|---|---|
| 01 | `cloud-m5-01-login.png` | 登录页（M5 文案） | 标题「值班控制台登录 · DutyFlow」；`app.css?v=10`；5 行证据链；副标题「输入控制台账号，继续处理事故、审批放行与复盘取证。」；页脚「DutyFlow M5 · 回放 · 复盘 · 证据包」；1440/1440 |
| 02 | `cloud-m5-02-console.png` | 控制台（admin） | 统计 `[14,11,1,2]`；14 行事故；导航 5 项；冻结徽标「交易时段冻结中」；审计链 259 条、校验通过 |
| 03 | `cloud-m5-03-replay-index.png` | 复盘台账 `/replay` | 统计 `[14,13,1,2]`；14 行；事故 14「已完成」+ `EV-20261229-4DF870 12-29 02:15 UTC · 共 2 次`；其余 13 行「未填写/未导出」；导航高亮「回放与复盘」 |
| 04 | `cloud-m5-04-incident-detail.png` | 事故 14 详情 | 动作「回放与复盘 / 刷新本页 / 原始 JSON」；4 份计划（`77ECB9` 已回滚止损、`35507C`/`2A7479`/`93BA69` 已完成）；时间线 31 条；存证 24 条；M5 说明文案 |
| 05 | `cloud-m5-05-replay-step.png` | 回放页 · 逐步回放（全页） | 4/62；当前项「提交四眼审批」高亮、前 3 条已回放；页脚「已回放至第 4 / 62 步 · 共 96 条记录（含审计层）」；同页可见编辑前复盘（5 字段、3 条改进项）与 259/34 证据面板 |
| 06 | `cloud-m5-06-replay-audit-layer.png` | 回放页 · 审计层（全页） | 仅审计 34 条可见；「审计 34」chip 激活；34/34；note「当前只显示审计层（34 条，含哈希明细）…」；页脚「当前仅显示「审计」层 34 条 · 共 96 条记录」 |
| 07 | `cloud-m5-07-postmortem.png` | 复盘面板（编辑前） | 状态「复盘已完成」；Markdown 下载 `/api/v1/incidents/14/postmortem.md?download=1`；4 份计划；12 条验证/回滚证据（`/quote` 验证失败 + 维护页回滚成功等）；5 字段回显；保存按钮与提示 |
| 08 | `cloud-m5-08-evidence.png` | 证据包面板（编辑前） | 整链校验通过；259 / 34 / `#0259` / 链尾哈希 `e5f5a0ca1007…`；校验时间 02:25:27 UTC / 10:25:27 CST；2 次导出（`EV-20261229-4DF870` ZIP 587.2 KiB、`EV-20261229-EAB34A` JSON 581.7 KiB）；7 文件清单；ZIP/JSON 下载表单 |
| 09 | `cloud-m5-09-postmortem-saved.png` | 保存复盘后（页面顶部） | notice「复盘已保存…并追加 postmortem.updated 审计…」；回放索引变 **叙事 63 / 审计 35**、生成 02:25:35 UTC；事故仍「待处置」 |
| 10 | `cloud-m5-10-postmortem-readonly.png` | `approver2` 只读复盘 | 无表单、无 `.pm-input`；只读提示；5 字段只读含第 4 条改进项；本事故 35 条 / 整链 262 条；仍可导出证据包 |
| 11 | `cloud-m5-11-replay-index-mobile.png` | 复盘台账 390px | 14 行卡片化；390/390；5 项导航；统计 `[14,13,1,2]`；行内「已完成/未填写」与导出列正确换行 |
| 12 | `cloud-m5-12-replay-mobile.png` | 回放页 390px（视口） | 390/390；标题、6 个 chips（全部 63 / 事件 3 / 审批 20 / 执行 35 / 治理 5 / 审计 35）、控制条、63/63 进度、说明与条目完整 |
| 13 | `cloud-m5-13-evidence-mobile.png` | 证据包 390px | 262 / 35 / `#0262` / 链尾哈希 `d681f45874a7…`；2 次导出；7 文件清单；ZIP/JSON 按钮；无横向溢出 |

说明：

- `consoleIssues=[]`；`failedRequests` 仅 1 条：`/api/v1/incidents/14/replay` —— 登出后的匿名探测（预期 401），非页面加载失败。
- 审计条数随采集轮次变化：smoke 后 247 → 采集脚本调试期间多轮登录/登出累计到 259 → 最终采集 259→260（真实复盘编辑）→ 262（`approver2` 登录与登出）→ 10:28 复核 264。截图 02/03/05/06/07/08 为 259，09 之后为 260/262；均 `valid=true`、无断链。
- 截图 05 是编辑前状态（3 条改进项），09 之后（10/11/13）含第 4 条改进项；`07` 与 `10` 的差异即真实编辑结果。
- 截图 12 为视口截图：页面滚动至面板，顶部移动导航为半透明磨砂（headless 截图不渲染 `backdrop-filter` 模糊，透出下方 disclaimer 的淡影，属已知截图伪影）；真实浏览器中为磨砂遮罩。
- 30080 仍为 k3s 行情演示入口（`/` 200 JSON `v1-good`），M5 未涉及；8080 才是控制台。

### 4.3 与 smoke 的互补关系

| 维度 | `smoke_m5.py`（约 10:15） | 助手 UI 重放（10:15–10:26） |
|---|---|---|
| 入口 | HTTP API + 表单 POST | 真实浏览器 UI（点击/表单/下载入口/移动端） |
| 事故 | #14 | #14（复用） |
| 复盘 | 补齐缺失字段（首次保存，`postmortem.updated` +1） | 追加第 4 条改进项（真实编辑，`postmortem.updated` +1） |
| 导出 | JSON + ZIP 各 1 次（`EV-EAB34A` / `EV-4DF870`） | 只查看导出记录与 7 文件清单，不新增导出 |
| 角色 | admin + oncall + approver2 | admin + approver2 |
| 只读/越权 | PUT 403、表单 303 `forbidden_role` | approver2 页面无表单、只读提示、仍可导出 |
| 回放校验 | API 层断言（分层/排序/双时区/链尾） | 页面播放器（逐步、审计层、chip、页脚、键盘提示） |
| 篡改检测 | 仅本地 `pytest` 覆盖（云端不篡改） | 云端不篡改；页面展示整链校验通过 |
| 登出守卫 | 旧 cookie 重放 303/401 | 匿名 `/replay` 303、replay API 401 |

---

## 5. 公网独立复核（10:28–10:30 CST，非验收脚本）

### 5.1 端点与匿名访问

| 探测 | 结果 |
|---|---|
| `GET http://47.106.37.90:8080/`（匿名） | 303 → `http://47.106.37.90:8080/login` |
| `GET /replay`（匿名） | 303 → `/login?next=%2Freplay` |
| `GET /incidents/14/replay`（匿名） | 303 → `/login?next=%2Fincidents%2F14%2Freplay` |
| `GET /api/v1/incidents`、`/api/v1/incidents/14/replay`（匿名） | 401（`application/json`） |
| `GET /healthz` / `/readyz` | 200；readyz：`database=ok`、`dedupe=ok`、`dedupe_backend=redis` |
| `GET /static/app.css` | 200 `text/css`；登录页引用 `app.css?v=10` |
| `GET http://47.106.37.90:30080/` | 200 `application/json`，`version=v1-good` |
| `30080/healthz`、`30080/quote?symbol=600519.SH` | 200 `application/json` |
| `47.106.37.90:30002`（HTTP）、`:3306`（MySQL 握手）、`:6379`（`PING`）、`:6443`（TLS） | 无应用层响应：HTTP 000；MySQL 0 字节；Redis 无回包；TLS EOF → **不可达** |
| `47.106.37.90:80`（HTTP） | 000（安全组仍放行但无服务；见 §9） |
| `47.106.37.90:22` | SSH banner 正常（安全组仍对 0.0.0.0/0 开放；见 §9） |

> 探测方法说明：本机网络对部分被拦端口可能先完成 TCP 握手、随后立即断开（0 字节/EOF）；因此以应用层响应判断：`curl` 对 30002/6443 返回 000，3306 无 MySQL 握手，6379 `PING` 无回包。结论与 M4 验收时一致：公网仅 22/8080/30080（及无服务的 80）有响应。

### 5.2 数据与审计复核

- 事故 14 回放：总 **98** 条 = 叙事 63（事件 3 / 审批 20 / 执行 35 / 治理 5）+ 审计 35；`postmortem.missing_fields=[]`、`has_record=true`；导出 2 条（`EV-20261229-4DF870` ZIP 601,283 B、`EV-20261229-EAB34A` JSON 595,645 B，均 `audit_valid=true`）；`counts={events:33, runs:4, steps:23, approvals:8, audit:35}`。
- 事故 12（`INC-20261228-5F1753`，M4 smoke 的真实回滚事故）：回放 27 条 = 叙事 18 + 审计 9；1 份计划 `RB-20261228-F70360` succeeded（6 步）；复盘未填写、未导出（符合预期：M5 验收只写事故 14）。
- 审计链（10:28）：`valid=true`，entries=**264**，`broken_at=null`，链尾 `#0264`，tip `81ac841c1ed1…`；本事故 35 条。
- 事故列表：14 条（open 11 / acknowledged 1 / resolved 2）——与 M4 验收后一致（M5 不改变事故状态）。

---

## 6. 证据清单

### 6.1 用户采集的云端主机证据（`docs/evidence/`，5 个）

| 文件 | 大小（云端） | 内容 |
|---|---|---|
| `M5-smoke.txt` | 2,038 B | `smoke_m5.py` 10 步输出（run=20261229021443），`M5 SMOKE PASSED`；事故 14 回放 90（叙事 59 + 审计 31；事件 3 / 审批 20 / 执行 35 / 治理 1）；补齐复盘；JSON `EV-20261229-EAB34A`（entries 243 → 244）、ZIP `EV-20261229-4DF870`（244 → 245）；最终 audit entries=247 |
| `M5-compose.ps.txt` | 1,898 B | `docker compose ps`：9 服务全部 Up（`app`、`nginx` 为本次重建、约 1 分钟前；`mysql` 10.0.2.1:3306、`redis` 10.0.2.1:6379、`nginx` 0.0.0.0:8080；`rabbitmq`/`prometheus`/`alertmanager`/`market-query-svc` 均 127.0.0.1） |
| `M5-app.log` | 7,463 B | `docker compose logs --tail=80 app`：smoke 全流程访问日志（匿名 `/replay`、回放页 303；回放/复盘/证据 API 401；登录、回放页、复盘只读 403、保存 422→200、表单 303、JSON/ZIP 导出、`format=xml` 422、缺失 404、登出与旧 cookie 401、healthz/readyz 200）；**无 traceback / 5xx** |
| `M5-healthz.json` | 64 B | `{"status":"ok","app":"DutyFlow","environment":"dev","checks":{}}` |
| `M5-readyz.json` | 118 B | `{"status":"ok","app":"DutyFlow","environment":"dev","checks":{"database":"ok","dedupe":"ok","dedupe_backend":"redis"}}` |

**归档状态**：**已回传归档**（2026-12-29 10:37 CST，`scp` 至本地 `docs/evidence/`，5 个文件大小均与云上一致，并随验收证据提交入库）。回传后核验：`M5-smoke.txt` 10/10 `M5 SMOKE PASSED`；`M5-compose.ps.txt` 9 服务与升级后状态一致；`M5-app.log` 中 smoke 请求的越权 403、校验 422、缺失 404、匿名 401 与登出守卫均与脚本断言一致，且无 traceback / 5xx；`M5-healthz.json`/`M5-readyz.json` 均为 ok（`dedupe_backend=redis`）。云上 `/opt/dutyflow/docs/evidence/M5-*` 为未跟踪文件，下次升级前请移到 `/opt/dutyflow-backup/`，避免未跟踪文件挡住 `git merge`。

### 6.2 助手采集（`docs/evidence/ui/cloud-m5/`）

- 13 张 PNG（见 §4.2）+ `capture-report.json`：`shots`（13 张名称/字节/尺寸）、`steps`（21 组断言快照：login、console、replayIndex、incident、replayAll、replayStep、replayAudit、postmortem、evidence、postmortemEdit、postmortemSaved、readonly、readonlyEvidence、mobileIndex、mobileReplay、mobileEvidence、guard 等）、`consoleIssues=[]`、`failedRequests`（1 条预期 401）。

### 6.3 代码与文档

- 提交：`a3e0865`（M5 功能：回放/复盘/证据包）；本次验收文档与截图随「M5: cloud acceptance…」提交入库（提交号见 `git log --oneline`；`a3e0865` 即云上 HEAD）。
- 文档：`docs/M5-REPLAY-POSTMORTEM.md`、本记录、`docs/evidence/M4-cloud-acceptance.md`（上一里程碑）、`docs/ROADMAP.md`、`README.md`。

---

## 7. 最终状态快照（10:28 CST）

- 代码：`/opt/dutyflow` HEAD `a3e0865`；云上工作区除 `docs/evidence/M5-*`（5 个未跟踪文件）外干净；旧 M4 证据在 `/opt/dutyflow-backup/`；升级前备份 `/opt/dutyflow-backup/dutyflow-m4-20261229-1000.sql`。
- 事故：14 条（待处置 11 / 处理中 1 / 已恢复 2）；事故 14 仍 open（演练事故，告警恢复不自动关单，设计如此），未做人工 ack/resolve。
- 复盘：事故 14 已完成（5 字段 + 第 4 条改进项，`updated_by=user:opsadmin`，更新于 02:25:35 UTC / 10:25:35 CST）；其余 13 条未填写（无部分填写）。
- 导出：2 条，均属事故 14：`EV-20261229-EAB34A`（JSON，7 文件，595,645 B，02:15:00 UTC，`user:oncall`）、`EV-20261229-4DF870`（ZIP，7 文件，601,283 B，02:15:01 UTC，`user:oncall`）；均 `audit_valid=true`、`audit_append_skipped=false`。
- 计划（run 1–13）：succeeded 4（9、11、12、13）、rolled_back 2（8、10）、expired 4（1、5、6、7）、planned 1（4）、rejected 2（2、3）；**M5 未新增 run**。
- 审计链：10:28 复核 `valid=true`，entries=**264**，链尾 `#0264`，tip `81ac841c1ed1…`；事故 14 关联 35 条（其中 M5 新增：`postmortem.updated` ×2、`evidence.exported` ×2；其余 31 条为 M4 验收期产生）。归档时一次登录探针使 entries 增至 265（仍 valid）；此后每次登录/保存/导出都会继续追加，以 `audit/verify` 实时结果为准。
- 冻结窗口：2026-12-29（周二）交易时段内，`frozen=true`（控制台徽标「交易时段冻结中」）；无人工覆盖。
- 入口/执行面：30080 200 JSON `v1-good`（entry normal）；8080 正常；k3s 3 工作负载保持 Running（M5 未触发执行器）。

---

## 8. 当天问题与观察

**M5 升级/验收未出现产品缺陷**；以下为过程中的操作/工具问题与观察：

| 编号 | 现象 | 原因 / 处理 |
|---|---|---|
| O1 | 备份命令「一直卡着」 | 用户一次粘贴两行；`mv` 仅回显未执行；`mysqldump` 实际已写完（`Dump completed on 2026-12-29 2:00:32`、12 张表、323 KB、无残留进程）→ 校验后继续，未重跑 |
| O2 | `git merge` 可能被未跟踪 `M4-*` 挡住 | M4 验收留在云上 `docs/evidence/` 的旧证据先移到 `/opt/dutyflow-backup/`（M4 教训 E11 的直接应用） |
| O3 | 采集脚本自身报错（`Invalid regular expression` / 登录后页面无变化） | 脚本在双引号 eval 字符串里 `\t` 转义失误；旧 `app.js?v=10` 被同一 Edge profile 启发式缓存 → 修正转义、清 profile 重采；**非产品问题**（`consoleIssues=[]`、最终一轮一次通过） |
| O4 | 无改动保存复盘时 notice 仍写「并追加 postmortem.updated 审计」 | 设计上无变化不写审计（`docs/M5-REPLAY-POSTMORTEM.md` §4）；`smoke_m5.py` 第 6 步以「无改动 POST 也必须返回 `postmortem_saved`」为断言，故未改文案；采集时用真实编辑（+1 审计）使 notice 与事实一致。记录为已知小项，M6 可决定是否调整文案 |
| O5 | 长时间未关闭事故的治理层条数较多（事故 1 为 19 条） | 治理层窗口 = 建档→恢复或当前；事故 1 仍 open，窗口覆盖 12-25 至 12-29 的全部冻结覆盖/清除记录——符合设计（README 已知限制已说明）；回放「全部」默认不含审计层，审计单独查看 |
| O6 | 公网 TCP 探测 30002/3306/6379/6443 看似「可连接」 | 本机网络对部分被拦端口先完成握手再断开（0 字节/EOF）；以应用层探测（curl 000、无 MySQL 握手、无 Redis 回包、TLS EOF）为准，结论与 M4 一致：不可达 |

---

## 9. 遗留与注意

1. **`M5-*` 5 个主机证据已回传归档**（2026-12-29 10:37 CST；见 §6.1）。云上 `docs/evidence/M5-*` 仍为未跟踪文件，下次升级前先挪到 `/opt/dutyflow-backup/`。
2. **安全组**（沿用 M4 遗留）：SSH(22) 仍对 0.0.0.0/0 开放、HTTP(80) 仍放行但无服务；30002/3306/6379/6443 应用层不可达；改 SSH 前先另开一个 SSH 会话验证；RDP 已删。
3. **复盘 notice 文案**（无变化保存）：见 O4；无功能影响。
4. **30080 无 Cache-Control**：仅演示入口，M4 已记录，M5 未涉及。
5. **台账保留**：事故 14 复盘已完成 + 2 次导出为真实验收数据，勿清理；`EV-*`、`postmortem.updated`/`evidence.exported` 审计均为真实记录。
6. **演示凭据**：`opsadmin` 管理员密码与 `oncall / approver1 / approver2` 固定演示密码只保存在服务器 `/opt/dutyflow/deploy/demo_users.txt`（600）与本地 `deploy/demo_users.txt`，不写入仓库与文档。
7. **ECS 到期**：2027-01-23；M6 与 2 月作品包需续费或迁移。
8. **回放不等于重新执行**：页面与 API 只读已落库记录；M5 导出有副作用（写 `evidence_exports` + `evidence.exported` 审计），非幂等；证据包含审计 payload/告警载荷/人工复盘等敏感材料，仅合成数据用于公开演示。

---

## 10. 回滚

- **代码回滚**：`git checkout c66419c`（M4 收尾版），`docker compose up -d --build --force-recreate app && docker compose restart nginx`；MySQL 已迁移 005（仅新增 `incident_postmortems`、`evidence_exports` 两张表，M4 代码不读取，兼容）；k3s 无需变更；`/replay` 页面与 M5 API 在旧代码下不存在（404），无数据损坏风险。
- **数据回滚**：仅在必要时用 `/opt/dutyflow-backup/dutyflow-m4-20261229-1000.sql` 恢复（会丢失 M5 期间产生的复盘、导出记录与审计；不建议）。
- **证据**：本地 `docs/evidence/` 与 `docs/evidence/ui/cloud-m5/` 为最终归档；云上 `/opt/dutyflow-backup/` 保留升级前备份与旧证据。

---

*记录人：助手（lead）；云上实操：用户。最后更新：2026-12-29 10:40 CST。*
