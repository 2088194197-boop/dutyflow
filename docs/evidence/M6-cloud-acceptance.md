# M6 云端验收记录（2026-12-30）

> 对象：DutyFlow M6「演示收尾包」——一键重置/造数（`scripts/demo_reset.sh` = `reset_demo.py` + `demo_seed.py`）、MySQL 备份、5–8 分钟演示分镜与作品包。
> 云主机：`root@47.106.37.90`（私网 `10.0.2.1`，阿里云华南 1 深圳，Rocky 9.8，4C8G）。**云上 `/opt/dutyflow` HEAD = `2809470`**（M6 修复版）。控制台 `http://47.106.37.90:8080`，演示行情入口 `http://47.106.37.90:30080`（k3s NodePort）。
> 验收人：用户（云上实操 + 采集证据）与助手（证据核验、无头 Edge 公网重放、公网复核）。记录时间：2026-12-30 10:30–10:45 CST。

## 1. 结论

**M6 云端验收通过。** 演示基线由 `bash scripts/demo_reset.sh --yes` 一次跑通（`===== 演示基线已就绪 =====`，无 Traceback），终态与设计一致：

| 检查项 | 结果 | 证据 |
| --- | --- | --- |
| 重置 + 造数 | 一次成功（stamp `261230022557`，约 1.5 分钟）；清空 3 事故 / 3 告警 / 39 条审计 / 4 个 Redis 会话键，保留 3 个演示账号，审计链归零为 GENESIS 后重建 | `docs/evidence/M6-demo-reset.txt` |
| 基线 A（已恢复） | `INC-20261230-2FF4FA`（id=1）；run `RB-20261230-267358` succeeded；告警恢复后事故保持 acknowledged，再手工 resolve；复盘 5 字段；ZIP 证据包 `EV-20261230-CAB596`（24315 字节） | `M6-demo-reset.txt`；`cloud-m6-05/10/11` |
| 基线 B（待处置） | `INC-20261230-34A1EE`（id=2）；维护页计划 `RB-20261230-E39889` 停在 0/2 待审批（审批队列 1 张可操作卡片，控制台顶部提示「1 份处置计划等待审批」） | `M6-demo-reset.txt`；`cloud-m6-02/04/06` |
| 基线 C（处理中） | `INC-20261230-8F83A6`（id=3）；回滚 run `RB-20261230-C85A6C` **已回滚止损**（响应 1504ms 超过 800ms 阈值，共尝试 3 次，自动打开维护页 503）；恢复后 close run `RB-20261230-69F32E` succeeded（入口 200）；部分复盘（缺 3 项）；JSON 证据包 `EV-20261230-C54768` | `M6-demo-reset.txt`；`cloud-m6-07/12/13` |
| 控制台 | 全部 3 / 待处置 1 / 处理中 1 / 已恢复 1；3 行事故；审计链 valid（造数后 41 条）；冻结提示「交易时段冻结中」（10:30 CST 属上午交易时段，造数临时覆盖已清） | `cloud-m6-02`、`capture-report.json` |
| 审批队列 | 待审批 1 / 已通过·等待执行 0 / 执行队列 0 / 已终结 3；历史 3 行（A 已完成、C 回滚已回滚止损、C 关闭维护页已完成） | `cloud-m6-04` |
| 复盘台账 `/replay` | 事故 3 / 待补充 2 / 复盘已完成 1 / 证据包导出 2；A 已完成 + `EV-20261230-CAB596`；B 未填写 / 未导出；C 待补充 3 项 + `EV-20261230-C54768` | `cloud-m6-03` |
| 审计链 | 造数后 `valid=true`、41 条；采集只登录/登出（只读，无业务写入），链尾推进至 `#0044` 仍 valid | `M6-demo-reset.txt`；`cloud-m6-11/13` |
| 备份 | `bash scripts/backup_mysql.sh --tag m6-demo`：`/opt/dutyflow-backup/dutyflow-m6-demo-20261230-103014.sql`，128058 字节、14 张表、权限 600、`Dump completed`、SHA-256 `fe652ceb9ac89a76787ae9cde0caa1da510b50e66bf20a1e422927509ceaf11d` | `docs/evidence/M6-backup.txt` |
| 云端健康 | 9 个 Compose 服务 Up；k3s 3 工作负载 Running、0 重启；healthz / readyz ok；30080 返回 v1-good JSON；app 日志近 300 行内 0 个 5xx、0 条 Traceback | `M6-compose.ps.txt`、`M6-k8s-workloads.txt`、`M6-healthz.json`、`M6-readyz.json`、`M6-entry.json`、`M6-app.log` |
| 公网只读重放 | 16 张截图 `docs/evidence/ui/cloud-m6/` + `capture-report.json`；无 console 异常；唯一失败请求是登出后探测匿名 API 的预期 401；仅新增登录/登出审计（41 → 44），未新增业务数据、未新增导出 | 见第 4、5 节 |
| 公网复核 | 8080 匿名 303/401；30080 200（v1-good）；30002 / 3306 / 6379 / 6443 应用层不可达（curl `000`） | 见第 6 节 |

**未做 / 遗留**：5–8 分钟演示视频待录；安全组 SSH 22 限源、HTTP 80 删除待人工执行（改 SSH 前先另开 SSH 验证）；`restore_mysql.sh` 恢复演练尚未在云端实跑（脚本 + 手册就绪，见第 9 节）；`git tag v1.0` 与简历定稿待做；ECS 2027-01-23 到期需续费/迁移。

## 2. 云端状态与上线方式

- 云上 `/opt/dutyflow`：M5 验收版本 `a3e0865` → M6：`34cda8c` → `b3afdc5` → **`2809470`**。
- M6 首次上线（12-29 14:06 CST 前）已按 M5 验收版本之上的方式重建 `app` 镜像并 `restart nginx`（`M6-compose.ps.txt`：`dutyflow-app` 创建于 20 小时前、`dutyflow-nginx` 20 小时前，说明本次 M6 修复阶段未再重建）。`34cda8c` 中的 `app/services/postmortem.py`（Markdown §5.3 表格截断修复）随那次重建生效。
- 之后两次修复（`b3afdc5`、`2809470`）只改 `scripts/demo_seed.py`、`tests/`、文档、README/ROADMAP，**不需要 rebuild、无迁移、无新服务/端口/环境变量**，只需同步代码后重跑造数。
- 12-29 晚与 12-30 上午 GitHub 直连多次超时/断流，最终用**本地增量 bundle** `D:\dsh\dutyflow-m6fix.bundle`（9368 字节，`main ^b3afdc5` → `2809470`）上传后合并：`git fetch /opt/dutyflow-m6fix.bundle main:refs/remotes/bundle/main && git merge --ff-only bundle/main`（`Updating b3afdc5..2809470`，10 files +406/−28）。合并后 `git log -1` = `2809470`，`scripts/demo_seed.py` 第 373 行 `def entry_ready(...)`、第 784 行 `lambda: entry_ready(args.entry_base, "v1-good")`。
- 数据库备份：造数后新增 `dutyflow-m6-demo-20261230-103014.sql`；此前已有 `dutyflow-m4-20261229-1000.sql`（323K，12 表）与 `dutyflow-m3-20261228-0914.sql`（131K）。旧证据归档在 `/opt/dutyflow-backup/`（`M4-*`、`M5-*`）。
- 未改动项：k3s 清单/镜像（3 工作负载沿用 M4）、`.env`、安全组、Nginx 配置、Compose 服务与端口。

## 3. 四次造数执行：两次脚本缺陷 + 一次未同步修复版 + 最终成功

| 次序 | 时间（CST） | 云上 HEAD | 结果 | 根因 / 处理 |
| --- | --- | --- | --- | --- |
| 首跑 | 12-29 14:06 | `34cda8c` | A 步后失败，finally 清理成功；B/C 未跑 | 脚本断言错：A 步先 ack，告警恢复后事故应为 `acknowledged`，脚本却要求 `open` → 产品语义正确（告警恢复不自动关单）。修：`check_alert_recovery_keeps_acknowledged`（`b3afdc5`） |
| 二次 | 12-29 14:27 | `b3afdc5` | A/B/C 与 `[清理]` 全部成功；C 末尾入口探测崩溃 | `scripts/demo_seed.py:775` 内联 lambda 把 `entry_info()` 三元组当单参数 → `TypeError`；C 的部分复盘/JSON 导出、`final_verify`、`[汇总]` 未执行。修：抽出 `entry_ready()` + 真实 `http_get` 探测（`2809470`），并补 `tests/test_m6_demo_seed_e2e.py`（FakeWorld + FakeKubectl 全链路 2 例） |
| 三次 | 12-30 09:56 | 仍 `b3afdc5`（未同步） | 同二次的 lambda 崩溃（stamp `261230015604`），A/B/C 与清理成功 | 云上 `git fetch` 失败后 `merge --ff-only` 显示 Already up to date，实际未更新；本次未 rebuild/迁移，数据已由 reset 清空重来 |
| **四次** | **12-30 10:30** | **`2809470`**（bundle 合并） | **成功**：`===== 演示基线已就绪 =====`，无 Traceback | 见第 1 节终态；证据 `M6-demo-reset.txt`（stamp `261230022557`） |

首跑与二次的失败证据留档在本地 `.preview/m6-first-run-failed/`（10 个文件）与 `.preview/m6-second-run-failed/`（8 个文件），不进仓库；三次失败（12-30 09:56）是在旧版 `b3afdc5` 上重演同一个 lambda 崩溃，未单独归档为目录（聊天截图可见），其数据随后被第四次 `demo_reset` 清空。`docs/evidence/` 只保留第四次成功证据。每次失败均由 `finally` 复位（k3s v1-good、入口 200、覆盖清、静默删），未留脏状态。

## 4. 用户采集的云端证据（8 个文件，已回传归档）

| 文件 | 大小 | 结论 |
| --- | --- | --- |
| `M6-demo-reset.txt` | 6798 B / 58 行 | 重置清空（incidents −3、alerts −3、audit_logs −39、freeze_overrides −0、Redis 4 键）；4 账号登录；临时覆盖 `force_open`（交易时段）+ 临时静默 `bf0cc7c7-e5b2-4e69-a7ab-e1ea5b743083`（360s）；A/B/C 全流程；清理复位；核对：事故 3（待处置 1 / 处理中 1 / 已恢复 1）、待审批 1、审计链 valid（41 条）、入口 200 `application/json`、行情 v1-good；无 Traceback |
| `M6-backup.txt` | 522 B | `dutyflow-m6-demo-20261230-103014.sql`，128058 字节、14 表、600、SHA-256 `fe652ceb…` |
| `M6-compose.ps.txt` | 1778 B | 9 服务 Up；mysql `10.0.2.1:3306`、redis `10.0.2.1:6379`、nginx `0.0.0.0:8080`、prometheus/alertmanager/market-query-svc/rabbitmq 绑 127.0.0.1、app/notifier 仅内网；app/nginx 创建于 20 小时前（M6 首跑时重建） |
| `M6-k8s-workloads.txt` | 1479 B | 3 Pod Running（executor / market-entry 2/2 / market-query-svc 1/1，0 重启；market-query-svc 为造数刚滚动出的新 Pod）；NodePort 30080、30002；3 Deployment 1/1 |
| `M6-healthz.json` | 64 B | `{"status":"ok","app":"DutyFlow","environment":"dev","checks":{}}` |
| `M6-readyz.json` | 118 B | `database=ok, dedupe=ok, dedupe_backend=redis` |
| `M6-entry.json` | 337 B | 30080 `/` 返回 `market-query-svc` `version=v1-good` JSON |
| `M6-app.log` | 44952 B / 300 行 | 访问日志状态码：200×169、201×6、303×4，**5xx=0**；无 `Traceback` / `ERROR` / `Critical`（仅 Pika 正常关闭的 INFO 行）；末尾为 nginx 健康检查 200 |

说明：`M6-app.log` 末尾 300 行以健康检查为主，App 的造数请求发生在更早的位置，未落入 tail 300；关键业务结果由 `M6-demo-reset.txt` 与云端只读重放（第 5 节）交叉验证。

## 5. 助手公网只读重放（16 张截图）

脚本：`.preview/capture-m6-cloud.mjs`（无头 Edge + CDP 9233，`rmSync` 清空 profile 防缓存；**只读**，不做保存/导出/审批/执行）。产物：`docs/evidence/ui/cloud-m6/`（16 PNG + `capture-report.json`）。`consoleIssues=[]`；`failedRequests` 仅登出后匿名探测 `/api/v1/incidents/1/replay` 的预期 401。

| # | 截图 | 页面 / 动作 | 关键断言（来自 `capture-report.json`） |
| --- | --- | --- | --- |
| 01 | `cloud-m6-01-login.png` | `/login` | 标题「值班控制台登录 · DutyFlow」；`app.css?v=10`；5 行证据链；副标题「…复盘取证」；页脚 M5（见第 8 节说明）；1440/1440 |
| 02 | `cloud-m6-02-console.png` | admin 登录后 `/` | 统计 `[3,1,1,1]`；3 行；顶部「1 份处置计划等待审批」；冻结 chip「交易时段冻结中」；导航 5 项且徽标 1；审计「已存证 42 条」 |
| 03 | `cloud-m6-03-replay-index.png` | `/replay` | 统计 `[3,2,1,2]`；3 行：C `待补充 3 项` + `EV-20261230-C54768`，B `未填写`/`未导出`，A `已完成` + `EV-20261230-CAB596`；审计 42 条 valid |
| 04 | `cloud-m6-04-approvals.png` | `/approvals` | 统计 `[1,0,0,3]`；待审批卡片 1 张「为行情服务打开 Nginx 维护页」`已通过 0/2 · 还差 2 票`；历史 3 行（`RB-20261230-69F32E` 已完成、`C85A6C` 已回滚止损、`RB-20261230-267358` 已完成）；冻结面板「交易时段冻结中」+ 管理员覆盖表单 |
| 05 | `cloud-m6-05-incident-a-resolved.png` | `/incidents/1` | `严重 / 已恢复`；1 份计划已完成（`RB-20261230-267358`）；处置区「事故已闭环，证据已归档」；4 张预案卡（因事故已 resolved，前置条件显示不满足）；时间线 12、审计 13 行 |
| 06 | `cloud-m6-06-incident-b-open.png` | `/incidents/2` | `警告 / 待处置`；计划 `RB-20261230-E39889` `待审批 0/2 已批`；处置区表单「确认接手 / 直接标记恢复」；时间线 4、审计 3 行；告警载荷 `ErrorRateHigh · firing` |
| 07 | `cloud-m6-07-incident-c-rolling.png` | `/incidents/3` | `严重 / 处理中`；2 份计划：`RB-20261230-69F32E` 已完成、`RB-20261230-C85A6C` 已回滚止损；时间线 19、审计 19 行；操作者 `user:opsadmin` |
| 08 | `cloud-m6-08-replay-step.png` | `/incidents/1/replay` → 点「提交四眼审批」 | 全量 34 条 = 叙事 21（事件 5 / 审批 5 / 执行 9 / 治理 2）+ 审计 13；点击后 5/21 可见，当前项「提交四眼审批」高亮，页脚「已回放至第 5 / 21 步 · 共 34 条记录（含审计层）」；无 `data-watch-url`（不自动刷新打断回放）；免责声明「回放是记录重放，不是重新执行」 |
| 09 | `cloud-m6-09-replay-audit-layer.png` | 点「审计 13」 | 仅审计层 13 条可见（13/13），仅「审计」chip 激活；说明文案切换为审计层；页脚「当前仅显示「审计」层 13 条 · 共 34 条记录（含审计层）」 |
| 10 | `cloud-m6-10-postmortem-a.png` | `#postmortem` | `复盘已完成`；5 字段回显（影响补充 140 / 根因 95 / 处置复盘 152 / 改进项 65 / 负责人 `oncall`）；1 份计划、3 条验证/回滚证据（r1 已跳过「未触发回滚」）；`复盘 Markdown` 下载链接 `/api/v1/incidents/1/postmortem.md?download=1` |
| 11 | `cloud-m6-11-evidence-a.png` | `#evidence` | `整链校验通过`；整链 42 / 本事故 13 / 链尾 `#0042`（`a6eec23782fe…`）；1 次导出 `EV-20261230-CAB596`（ZIP，7 文件，119.8 KB，bundle `ce466a92c36e724a…`，manifest `5b33f55ca605bcc4…`）；7 个文件清单；导出 ZIP/JSON 表单 |
| 12 | `cloud-m6-12-postmortem-c-readonly.png` | approver2 看 `/incidents/3/replay` `#postmortem` | `待补充 3 项`；无表单；只读提示「当前角色只读查看；保存复盘需要值班员或管理员。」；2 份计划（回滚已回滚止损 + 关闭维护页已完成）、6 条验证/回滚证据；缺失项=处置复盘 / 改进项 / 复盘负责人 |
| 13 | `cloud-m6-13-evidence-c.png` | 同页 `#evidence` | 整链 44 / 本事故 19 / 链尾 `#0044`（`ba5df9fd3eac…`）；1 次导出 `EV-20261230-C54768`（JSON，7 文件，234.0 KB，bundle `376fbd23233fd618…`，manifest `c34580308981e521…`） |
| 14 | `cloud-m6-14-console-mobile.png` | 390×844 `/`（approver2） | 统计 `[3,1,1,1]`；3 行卡片化；顶部提示仍在；移动导航 5 项；`scrollW=clientW=390` |
| 15 | `cloud-m6-15-replay-mobile.png` | 390×844 回放 A（视口） | `scrollW=clientW=390`；chips 与进度 21/21；说明与时间线卡片；`scrollY=695` |
| 16 | `cloud-m6-16-evidence-mobile.png` | 390×844 `#evidence`（A） | 整链 44 / 本事故 13 / `#0044`；`EV-20261230-CAB596`；7 文件；`scrollW=clientW=390` |
| — | 登出守卫 | 登出后访问 `/replay`、探测 API | `/replay` → 303 `/login?next=%2Freplay`；`/api/v1/incidents/1/replay` → 401 |

### 5.1 计数说明（以截图自身为准）

- 造数结束时（`M6-demo-reset.txt`）审计链 **41 条** = 4 次登录 + 2 条交易时段临时覆盖/清除 + A 13 条 + B 3 条 + C 19 条；非交易时段造数应为 39 条。
- 只读重放中：admin 登录 +1 → 42（截图 02/03/11）；approver2 流程含登出 + 登录 +2 → 44（截图 13/14/16）；每次页面上「整链记录」是该页加载时的实时值。
- 截图 11 的导出 `EV-20261230-CAB596` 显示 `ZIP · 7 文件 · 119.8 KB` 是 **bundle 字节数（7 文件 UTF-8 之和）**；造数日志里的 `24315 字节` 是实际 zip 归档大小（压缩后），两者不矛盾。

### 5.2 与 `smoke_m5` 的关系

`smoke_m5.py` 是 M5 的写入型验收（保存复盘、导出 JSON/ZIP），本次未重跑；M6 验收重点是「演示基线重建 + 回放/复盘/证据包可读」：只读重放覆盖了 A 的完整复盘与 1 次 ZIP 导出、C 的部分复盘与 1 次 JSON 导出、B 的 0/2 待审批与未填写状态，且审计链全程 valid。

## 6. 公网独立复核（2026-12-30 10:36 CST，匿名 curl）

| 请求 | 结果 |
| --- | --- |
| `GET :8080/` | 303 → `http://47.106.37.90:8080/login` |
| `GET :8080/replay` | 303 → `/login?next=%2Freplay` |
| `GET :8080/incidents/3/replay` | 303 → `/login?next=%2Fincidents%2F3%2Freplay` |
| `GET :8080/api/v1/incidents`、`/api/v1/incidents/1/replay` | 401（`application/json`） |
| `GET :8080/healthz`、`/readyz` | 200 `application/json` |
| `GET :8080/static/app.css` | 200 `text/css` |
| `GET :30080/` | 200 `application/json`：`market-query-svc` · `v1-good` |
| `GET :30080/healthz`、`/quote?symbol=600519.SH` | 200 `application/json` |
| `:30002`、`:3306`、`:6379`、`:6443`（HTTP/TCP 探测） | curl `000`，应用层无响应（与 M4/M5 一致） |

安全组（沿用 M4/M5 现状）：入方向 30080、8080、SSH(22, 0.0.0.0/0)、ICMP、HTTP(80)；RDP(3389) 已删除。**SSH 22 限源与 HTTP 80 删除仍未执行**（见第 9 节）。

## 7. 最终状态快照（2026-12-30 10:34 CST，采集结束时）

- 云上 HEAD：`2809470`；工作区仅剩 `docs/evidence/M6-*` 未跟踪（已 scp 回本地，归档后建议 `mv` 到 `/opt/dutyflow-backup/m6/` 再拉代码）。
- 事故：`INC-20261230-8F83A6`（id=3，处理中）、`INC-20261230-34A1EE`（id=2，待处置）、`INC-20261230-2FF4FA`（id=1，已恢复）。
- 计划：`RB-20261230-69F32E` 已完成（C 关闭维护页）、`RB-20261230-C85A6C` 已回滚止损（C 回滚）、`RB-20261230-E39889` 待审批 0/2（B 打开维护页）、`RB-20261230-267358` 已完成（A 回滚）。
- 导出：A `EV-20261230-CAB596`（ZIP）、C `EV-20261230-C54768`（JSON）；B 无。
- 复盘：A 已完成（5 字段）；C 待补充 3 项；B 未填写。
- 审计链：`valid=true`；采集后 44 条、链尾 `#0044`、`last_hash=ba5df9fd3eac…`；随后随时点增长（登录审计），以 `GET /api/v1/audit/verify` 实时结果为准。
- 冻结窗口：2026-12-30 上午交易时段（09:15–11:30）→ frozen=true；临时覆盖已清，无人工覆盖。
- k3s：`market-query-svc` v1-good、`market-entry` normal、`executor` 1/1；入口 30080 = 200 `v1-good`；无残留静默、无残留覆盖。
- 备份：`/opt/dutyflow-backup/dutyflow-m6-demo-20261230-103014.sql`（128058 B，SHA-256 `fe652ceb…`）。
- 数据可随时重置：`bash scripts/demo_reset.sh --yes`（清空 + 重建 A/B/C，约 2–2.5 分钟）；录屏前建议先跑一次，确保从干净基线开始。

## 8. 已知小项与说明

1. **UI 版本标识仍为 M5**：登录页/页脚/说明条写 `M5 · 回放 · 复盘 · 证据包`。M6 是演示收尾与作品包，不改业务功能与界面；为避免为两处标签再触发一次云端 rebuild，本次保留 M5 标识，并在 README/路线图中明确「M5 为最后功能版本，M6 为演示/作品包」。
2. **造数时间约 1.5 分钟**（本次 10:30:14 备份 → 10:30:26 完成，不含静默等待；若告警清空慢会多等 10–90 秒）。
3. `M6-app.log` 仅保留末尾 300 行，造数期间的部分访问日志未包含（见第 4 节说明）。
4. 30080 演示入口无 `Cache-Control`（非产品缺陷）；浏览器可能复用旧页面，验收/截图时用无痕或查询串穿透。
5. 造数中的告警为合成 webhook（避免依赖真实告警时序）；A/C 的 K8s 版本切换、rollback、Nginx 维护页切换、验证与自动回滚仍走真实执行器。
6. 演示凭据：管理员 `opsadmin`（密码为 `.env` 中设置值）、`oncall / approver1 / approver2`（`deploy/demo_users.txt`，不入库）。`docs/evidence/` 与本文档均不含明文密码。
7. 备份恢复演练：`backup_mysql.sh` 已实跑并校验；`restore_mysql.sh` 为破坏性操作（恢复前自动备份），建议录屏与安全组收尾完成后再演练，步骤见 `docs/M6-DEMO-PLAYBOOK.md` 第 5 节。

## 9. 遗留与下一步

1. 录 5–8 分钟演示视频（分镜见 `docs/M6-DEMO-PLAYBOOK.md` 第 4 节）：建议先 `bash scripts/demo_reset.sh --yes` 重置，再按 0:00–5:30 六段走；结尾展示审计链 valid 与 30080 入口。
2. 安全组收紧：删除 HTTP(80)；SSH(22) 从 `0.0.0.0/0` 收到当前出口 IP（先另开一个 SSH 会话验证再改，避免锁死）；保留 8080、30080；不得放行 30002/3306/6379/6443/9090/9093/15672。
3. `git tag v1.0`（本地 tag + push）与简历定稿（按目标岗位微调 `docs/portfolio/RESUME-BULLETS.md`）。
4. ECS 到期 2027-01-23：跨 2 月作品集需续费或迁移；若迁移，备份 SQL + 仓库 + `deploy/demo_users.txt` + `.env` 即可重建。
5. 可选（已砍）：Grafana/Loki、真实 IM 通知、Nginx `limit_req`。

## 10. 回滚

- 代码：`cd /opt/dutyflow && git checkout b3afdc5`（回退到 M6 二次修复前）或 `a3e0865`（回退到 M5 验收版）；M6 修复只涉及脚本/文档/测试，回退后无需重建 `app`。
- 数据：`bash scripts/restore_mysql.sh /opt/dutyflow-backup/dutyflow-m6-demo-20261230-103014.sql --yes` 可恢复到造数完成后的基线；更早状态用 `dutyflow-m4-20261229-1000.sql`（M4 验收后、M5 数据之前）。
- 再次演示：`bash scripts/demo_reset.sh --yes`（清空 + 重建）；只清空用 `--yes --clean-only`；只造数用 `python3 scripts/demo_seed.py`（要求库干净）。

---

*记录人：助手（lead）；云上实操与证据采集：用户；证据：`docs/evidence/M6-*`（8 个主机文件）、`docs/evidence/ui/cloud-m6/`（16 张截图 + `capture-report.json`）；最后更新：2026-12-30 10:45 CST。*