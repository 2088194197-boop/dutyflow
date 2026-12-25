# M3 云端验收记录（2026-12-25）

> 环境：阿里云 ECS `47.106.37.90`（华南1 深圳，Rocky 9.8，4C8G），代码 `/opt/dutyflow`，公网入口 `http://47.106.37.90:8080`。
> 云上版本：`931597f`（`main`，含 M3 全部功能 + 固定演示凭据 + 单密码显隐修复），登录页引用 `app.css?v=8`。

## 1. 结论

M3「Runbook DSL + 多角色 RBAC + 四眼审批 + 交易时段冻结 + dry-run 处置计划」**云上验收通过**：

- 云上 9 个服务正常运行（`docker compose up -d --build` 12/12：3 镜像重建 + 9 容器）；迁移 001/002/003 已完成；演示账号 `oncall` / `approver1` / `approver2` 使用固定密码（`deploy/demo_users.txt`，`m3_prepare.sh` 默认复用不轮换），管理员 `opsadmin` 为 `.env` 内置管理员；
- 09:52 CST 用户在云上执行 `smoke_m3.py`：14/14 `M3 SMOKE PASSED`（run=20261225015249，审计 entries=51），生成事故 `#6` 与计划 `#1/#2`，结束时覆盖已清除；
- 用户按 [M3-RUNBOOK-APPROVAL.md](../M3-RUNBOOK-APPROVAL.md) 第 10.4 节完成人工 9 步验收（登录/预案库/审批队列/冻结窗口/写入与清除覆盖/计划审批/请求执行），未留截图；云上数据与审计记录可佐证（事故 `#7` 上 `#4` 草稿、`#3` 被驳回、`#5` 已请求执行，覆盖已清除）；
- 助手于 2026-12-25 10:29–10:33 CST 使用本机无头 Edge（CDP，直连公网 `http://47.106.37.90:8080`）**自动重放完整多角色验收流程**并补齐 12 张截图：`docs/evidence/ui/cloud-m3/cloud-m3-01..12-*.png` + `capture-report.json`；全过程无 JS 异常、无失败请求（`consoleIssues=[]`、`failedRequests=[]`）；
- 重放结束后复核：冻结窗口回到自动「交易时段冻结中」、人工覆盖为空、审计链 `valid=true entries=115`、待审批/已通过待执行计划均为 0；
- `M3-*` 终端证据（7 个文件）已由用户回传并归档到 `docs/evidence/`：`M3-smoke.txt`、`M3-compose-ps.txt`、`M3-healthz.json`、`M3-readyz.json`、`M3-runbooks-validate.txt`、`M3-users.txt`、`M3-app-log.txt`（详见第 5 节）。

## 2. 用户验收记录（09:52–10:26 CST）

### 2.1 端到端 smoke（09:52 CST，`M3-smoke.txt`）

- `smoke_m3.py` 14/14 全部通过、`M3 SMOKE PASSED`（run=20261225015249）：健康检查 → 匿名拦截 → 管理员登录/预案库/审批队列 → `force_open` 覆盖 → webhook 建事故 `#6 INC-20261225-E582B5` → 生成 dry-run 计划 `#1` → 提交审批 → 四眼 1/2→2/2 → 角色边界（审批人不能生成计划、值班员不能写覆盖）→ 管理员自审被拒 → 审批人驳回 `#2` → 请求执行 `#1` → 冻结窗口 break-glass 必填 → 审计链 valid（entries=51）→ 清除覆盖/登出/旧 Cookie 重放被拦；
- 结束时覆盖已清除并恢复自动「交易时段冻结中」。

### 2.2 浏览器人工 9 步（约 10:10–10:26 CST，未留截图）

用户按第 10.4 节完成全部 9 步（m02436、m02460 反馈）；云上遗留数据与时间线佐证：

| 步骤 | 云上可见结果 |
| --- | --- |
| 登录 4 个角色 | `opsadmin`、`oncall`、`approver1`、`approver2` 均使用固定密码登录成功（旧随机密码已 401） |
| 审批队列 + 冻结窗口（覆盖前） | 交易时段冻结中、人工覆盖未设置 |
| 写入「不冻结」覆盖 | 2026-12-25 `force_open` 覆盖生效，审计新增 `config.change_window_override` |
| 生成/提交/审批/请求执行 | 事故 `#7 INC-20261225-4F16CF`：`#4 RB-20261225-B651EA` 为已生成未提交草稿；`#3 RB-20261225-44995A` 被 approver1 驳回（说明「影响范围超出当前事故等级，改为只读排查」）；`#5 RB-20261225-0200B4` 经双人审批（02:21:11 UTC）后由 `oncall` 请求执行（02:24:20 UTC） |
| 清除覆盖 | 覆盖已清除，恢复自动「交易时段冻结中」，`OVERRIDES · 未来 14 天 = 0` |

> 说明：用户操作发生在前；助手重放只新增了 `#6 RB-20261225-F6F40A`（事故 `#1`），未修改或删除用户产生的计划/审计。

## 3. 助手自动化重放（10:29–10:33 CST，可复现）

脚本：`.preview/capture-m3-cloud.mjs`（Node 24 + 无头 Edge，CDP 端口 9229；目标 `http://47.106.37.90:8080`；自动接受两次 `confirm`；页面均为整页截图）。

| # | 角色 | 操作 / 断言 | 截图 |
| --- | --- | --- | --- |
| 1 | 匿名 | 登录页 title「值班控制台登录 · DutyFlow」，引用 `app.css?v=8` | 01-login |
| 2 | opsadmin | `/approvals` 覆盖前：badge「冻结中」、label「交易时段冻结中」、人工覆盖「未设置」、OVERRIDES 0 | 02-approvals-frozen |
| 3 | opsadmin | 写入 2026-12-25 / `force_open` /「M3 云验收：临时放开执行窗口」→ notice「冻结覆盖已保存」、badge「可执行」、label「不冻结（人工覆盖）」、OVERRIDES 1 条 | 03-approvals-override-open |
| 4 | oncall | 打开事故 `#1 INC-20261223-68FFB7`（3 个前置条件全通过）→ 对 `rollback-market-query` 生成计划 → `#6 RB-20261225-F6F40A`，状态「已生成计划 待提交」 | 04-run-planned |
| 5 | oncall | 提交四眼审批 → notice「已提交四眼审批」、状态「待审批 0/2」、四眼 0/2、审计 2 条 | 05-run-pending-0of2 |
| 6 | approver1 | 审批队列可见 `#6` 待审批（0/2，还差 2 票）→ 填备注「已核对回滚版本与影响范围，同意执行。」通过 → 状态「待审批 1/2」、审计 3 条 | 06-approvals-pending、07-run-pending-1of2 |
| 7 | approver2 | 填备注「同意，维护窗口与回滚步骤已确认（M3 云验收）。」通过 → 状态「已通过 2/2 已达成」；审批人视图无执行表单 | 08-run-approved-2of2 |
| 8 | oncall | 打开 `#6` 计划页（`forms=['/runbook-runs/6/execute']`）→ 填备注请求执行 → notice「执行请求已记录」、状态「已请求执行 待执行」、审计 5 条、审计链 entries=109 | 09-run-execution-requested |
| 9 | opsadmin | `/approvals` 清除覆盖 → notice「冻结覆盖已清除」、badge「冻结中」、label「交易时段冻结中」、人工覆盖「未设置」、OVERRIDES 0、历史 5 条（含 `#6` 已请求执行） | 10-approvals-frozen-restored |
| 10 | oncall | 值班台：统计 全部 7 / 待处置 4 / 处理中 1 / 已恢复 2，冻结 chip「交易时段冻结中」，7 行事故 | 11-console-restored |
| 11 | oncall | 处置预案库：3 个预案卡片（只读排查 / Nginx 维护页 / 回滚）正常渲染 | 12-runbooks |

关键值（`docs/evidence/ui/cloud-m3/capture-report.json`）：

- 登录页与预案库均加载 `http://47.106.37.90:8080/static/app.css?v=8`；
- 审批链：`approver1` 通过于 2026-12-25 02:32:01 UTC，`approver2` 通过于 02:32:07 UTC，执行请求 02:32:13 UTC（`user:oncall`）；
- 审计链在 2/2 通过时 106 条、执行请求后 109 条、清除覆盖后复核 115 条；
- 重放结束复核：`window.frozen=true`、`label=交易时段冻结中`、`override=null`；run `#6` 为 `execution_requested`；`pending_approval/approved` 计划 0 条；事故 7 条（4 open）；`audit/verify` → `valid=true, entries=115`。

## 4. 公网独立复核点

- 匿名访问 `/` → `303 /login`；`/api/v1/incidents`、`/api/v1/notifications` → `401`；`/healthz`、`/readyz` → `200`（`database=ok`、`dedupe_backend=redis`）；
- 固定密码可登录、旧随机密码 401（2026-12-25 早间探测）；
- 登录页仅一个密码显隐按钮（`app.css?v=8` 已含 `::-ms-reveal` 隐藏规则；此前 v7 的浏览器原生「双眼」已消失）；
- 角色边界由页面与 API 双重约束：值班员不能审批、审批人不能生成计划/发起执行、仅管理员可写/清冻结覆盖；自审与重复投票返回 403/409（本地 14 步 smoke 与 pytest 覆盖，云上由 06/08 截图与审计验证）；
- 验收后公网复核登录 1 次（`opsadmin`）→ `audit/verify` 为 `valid=true, entries=116`（每次登录写审计，属预期）。

## 5. 证据清单

云上验收截图（`docs/evidence/ui/cloud-m3/`，2026-12-25 10:31–10:32 CST 截取）：

- `cloud-m3-01-login.png` … `cloud-m3-12-runbooks.png`（12 张）；
- `capture-report.json`（上述断言与截图字节数）。

云上终端证据（`docs/evidence/M3-*`，2026-12-25 回传）：

| 文件 | 内容摘要 |
| --- | --- |
| `M3-smoke.txt` | run=20261225015249，14/14，`M3 SMOKE PASSED`；事故 A `#6 INC-20261225-E582B5`；`audit chain valid (entries=51)`；覆盖清除后自动冻结 |
| `M3-compose-ps.txt` | 9 个容器 Up：app/notifier 23 分钟前重建、nginx Up 4 分钟（重启后）、market-query-svc/prometheus/alertmanager/mysql/redis/rabbitmq 正常；仅 nginx 绑 `0.0.0.0:8080`，其余中间件/可观测端口仅 `127.0.0.1` |
| `M3-healthz.json` | `{"status":"ok","app":"DutyFlow","environment":"dev","checks":{}}` |
| `M3-readyz.json` | `database=ok`、`dedupe=ok`、`dedupe_backend=redis` |
| `M3-runbooks-validate.txt` | 3 个预案校验通过：inspect `1477c62e1780…` / open-maintenance `be0e4fc4b8d1…` / rollback `0c9109b2155c…`（与本地一致） |
| `M3-users.txt` | `oncall`(requester)、`approver1`(approver)、`approver2`(approver)，均 ACTIVE=yes |
| `M3-app-log.txt` | 120 行近期访问日志：健康检查、方案页/审批页/登出 303 等，无 error/traceback |

## 6. 云上最终状态快照（2026-12-25 10:35 CST 复核）

| 项 | 值 |
| --- | --- |
| 事故 | 7 条：`#7 INC-20261225-4F16CF`(open)、`#6 INC-20261225-E582B5`(open)、`#5 INC-20261224-CB249B`(resolved)、`#4 INC-20261224-6FA3CF`(resolved)、`#3 INC-20261223-519F61`(acknowledged)、`#2 INC-20261223-735330`(open)、`#1 INC-20261223-68FFB7`(open) |
| 处置计划（6 条） | `#6 RB-20261225-F6F40A` inc1 rollback **execution_requested**（助手重放）；`#5 RB-20261225-0200B4` inc7 rollback **execution_requested**（用户验收）；`#4 RB-20261225-B651EA` inc7 rollback **planned**（用户验收草稿，未提交）；`#3 RB-20261225-44995A` inc7 rollback **rejected**（approver1）；`#2 RB-20261225-53B947` inc6 inspect **rejected**（approver1，smoke 自审场景）；`#1 RB-20261225-53286E` inc6 rollback **execution_requested**（smoke） |
| 待审批 / 已通过待执行 | 0 / 0 |
| 冻结窗口 | 自动交易时段冻结中；人工覆盖 `null`（`freeze_overrides` 当天无记录） |
| 审计链 | `valid=true`：重放结束时 entries=115；验收后复核登录一次后 entries=116 |
| 运行容器 | app / nginx / notifier / prometheus / alertmanager / market-query-svc / mysql / redis / rabbitmq（9 个） |

## 7. 遗留与注意

1. **小瑕疵（不影响功能）**：`/approvals` 侧栏 330px 宽时，OVERRIDES 行的「清除」按钮会折成两行（`03` 截图可见）；可在 `app.css` 用 `.override-row > form { flex: none; }` + `.clear-btn { white-space: nowrap; }` 收紧，留给 M4 样式清理。
2. **演示数据**：云上保留 7 条事故与 6 条计划作为展示数据；`#6` 为助手验收重放产生，`#1/#2` 为 smoke 产生，属正常证据。
3. **账号安全**：固定演示密码只存在云上/本地 `deploy/demo_users.txt`（600、已 gitignore）与 DB；仓库与文档不保存明文。管理员 `opsadmin` 密码仅用户持有；上线公网期间只用于演示，不接入真实数据。
4. **审计增长**：每次登录/登出都会追加审计，entries 会随验收继续增长；校验以 `valid=true` 为准。
5. **M4 入口**：`runbook_runs` 中 `execution_requested` 的计划（`#1/#5/#6`）即 M4 执行器的待消费队列；`#4` 为 `planned` 草稿可由值班员继续提交；真实 K8s/Nginx 执行、验证回写、幂等锁与失败补偿在 M4 实现。

## 8. 回滚

本次验收未改动表结构（迁移仅为 003 新增表）；回滚应用可按 [M3-RUNBOOK-APPROVAL.md](../M3-RUNBOOK-APPROVAL.md) 第 10.6 节执行；演示数据无需清理。
