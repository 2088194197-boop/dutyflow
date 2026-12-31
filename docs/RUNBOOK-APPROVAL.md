# 审批与冻结：Runbook DSL、四眼审批与交易时段冻结

> 状态：2026-12-24 本地完成（`pytest` 48 passed；14 步 `scripts/smoke_m3.py` 通过；11 张界面截图审阅通过）；2026-12-25 演示账号改为固定密码并新增 3 个用例（`pytest` 51 passed）；**2026-12-25 云主机验收通过**（云上 `931597f`，12 张云验收截图 `docs/evidence/ui/cloud-m3/`，记录见 [evidence/M3-cloud-acceptance.md](evidence/M3-cloud-acceptance.md)）。云主机步骤见第 10 节。
> 关联文档：[登录与界面：单用户登录与值班台界面重做](AUTH-UI.md) · [告警与通知：告警与值班状态机](ALERT-ACTION.md) · [README](../README.md)

## 1. 这一阶段做了什么

审批与冻结阶段把 DutyFlow 从「告警 → 事故 → 确认/恢复」推进到「事故 → 处置计划 → 四眼审批 → 请求执行」，并第一次把**金融交易时段的变更纪律**写进代码：

| 能力 | 说明 |
| --- | --- |
| 多角色 RBAC | `值班员 / 审批人 / 管理员` 三种角色；登录从单用户升级为数据库账号 + 环境管理员（`opsadmin`），会话仍存 Redis |
| Runbook DSL | YAML 声明式预案：前置条件、爆炸半径、步骤、验证、回滚；动作白名单 + 参数约束；加载时校验并计算 `sha256` |
| 处置计划（dry-run） | 从事故页对某个预案生成计划：保存预案快照与摘要，**只计算、不执行**；进入审批/执行前校验预案是否漂移 |
| 四眼审批 | 2 名审批人同意才能通过；发起人/生成人不能审批自己的计划；同一审批人只能投一票；审批窗口与执行窗口默认 30 分钟 |
| 交易时段冻结 | 周一至周五 CST 09:15–11:30、13:00–15:00，破坏性预案默认冻结：提交审批须填写 break-glass 原因，未获 break-glass 的执行请求被拒绝；管理员可按日期覆盖（全天冻结/不冻结）；紧急放行须写明 break-glass 原因并留痕 |
| 审批队列 | `/approvals`：待审批、已通过待执行、已请求执行、驳回/过期；管理员可设置/清除冻结覆盖 |
| 审计与时间线 | 计划、审批、驳回、执行请求、过期、冻结覆盖全部进审计链（SHA-256 链）与事故/计划时间线；本阶段**不**发 MQ 通知 |

仍未实现（执行器与回放）：真正执行 `kubectl rollout undo` 与 Nginx 维护页切换、执行结果/验证结果回写、回放与复盘、K8s 部署、真实 IM 通知、Grafana/Loki。

## 2. 角色与权限矩阵

| 角色 | 登录来源 | 可生成计划 | 可提交审批 | 可审批/驳回 | 可请求执行 | 可改冻结覆盖 | 可确认/恢复事故 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 值班员 requester | `users` 表（`seed_users.py`） | ✅ | ✅ | ❌ | ✅ | ❌ | ✅ |
| 审批人 approver | `users` 表 | ❌ | ❌ | ✅ | ❌ | ❌ | ❌ |
| 管理员 admin | `users` 表或 `.env` 的 `ADMIN_USERNAME`（`opsadmin`，显示名「平台管理员」） | ✅ | ✅ | ✅（不能审自己的计划） | ✅ | ✅ | ✅ |
| 未登录 | — | 303 → `/login`（API 401） | — | — | — | — | — |

实现位置：`app/services/users.py`（`permissions_for(role)`、`authenticate()`、`resolve_session()`）、`app/main.py` 的 `_can_for()` 与 `require_role()`（API 硬校验）；页面按钮可见性只是提示，API 会再校验一次。

- 审批人/管理员的「可审批」还要求：计划状态为 `pending_approval`、操作者不是发起人/生成人、且尚未投过票；管理员也不例外的自审禁止由 `self_approval_forbidden` 拦下。
- 操作者一律取自登录会话（`user:<username>`），不接受 `X-Actor` 等请求头伪造。
- 环境管理员来自 `.env` 的 `ADMIN_USERNAME` / `ADMIN_PASSWORD_HASH`（PBKDF2 600k）；数据库账号由 `scripts/seed_users.py` 写入，首次部署执行 `bash scripts/m3_prepare.sh`。

## 3. Runbook DSL 与内置预案

### 3.1 文件结构

`runbooks/*.yaml` 在应用启动时加载、校验（`app/runbooks.py`，结果 `lru_cache`；改 YAML 需重启 app）。每个预案包含：

```yaml
name: rollback-market-query          # 唯一标识，URL 与审计里使用
title: 回滚行情查询服务到上一版本
version: "1.0"
description: ...
risk: high                           # low | medium | high
destructive: true                    # 破坏性：触发交易时段冻结与四眼审批
service: market-query-svc
preconditions:                       # 生成计划前逐条评估，不通过则禁止生成
  - { kind: service_in, values: [market-query-svc], description: 仅处理 market-query-svc 的事故 }
  - { kind: alertname_in, values: [HighLatency, ErrorRateHigh], description: 仅当 P99 延迟或 5xx 比例告警时使用 }
  - { kind: incident_not_resolved, description: 事故未恢复时才允许回滚 }
blast_radius: { services: [...], scope: ..., user_impact: ..., data_risk: ..., reversible: true }
steps:                               # 白名单动作；每步 id 全局唯一
  - { id: inspect, title: 记录回滚前发布状态, action: k8s.get_rollout, params: { namespace: dutyflow, deployment: market-query-svc } }
  - { id: undo, title: 回滚到上一 revision, action: k8s.rollout_undo, params: { namespace: dutyflow, deployment: market-query-svc } }
  - { id: health, title: 回滚后健康检查, action: http.check, params: { url: http://market-query-svc:9102/healthz, expect_status: 200 } }
verification:                        # 验证步骤（同样只 dry-run 展示）
  - { id: v1, ... }
rollback:                            # 回滚方案（破坏性必填）
  - { id: r1, ... }
```

### 3.2 动作白名单（`app/runbooks.py`）

| action | 参数约束 | 展示语义 |
| --- | --- | --- |
| `k8s.get_rollout` | `namespace: dutyflow`、`deployment: market-query-svc` | 只读 K8s 状态（执行器真实执行） |
| `k8s.rollout_undo` | 同上 | 会改变状态：回滚到上一 revision |
| `nginx.enable_maintenance` | `upstream: market-query-svc` | 会改变状态：打开 Nginx 维护页（503） |
| `nginx.disable_maintenance` | `upstream: market-query-svc` | 会改变状态：恢复 upstream 转发 |
| `http.check` | URL 仅允许 `http://market-query-svc:9102/…`、`http://127.0.0.1:9102/…`、`http://app:8000/…`、`http://127.0.0.1:8000/…`；`expect_status` 默认 200 | 只读健康/业务检查 |

规则：步骤 id 在整个预案内唯一；`destructive: true` 必须同时提供 `verification` 与 `rollback`；未声明的动作、越界 URL、越界 namespace/deployment 都会在启动加载时报错。`scripts/validate_runbooks.py` 可单独校验并输出每个预案的 `sha256`（用于审计快照对照）。

### 3.3 三个内置预案

| 文件 | 标题 / 风险 | 破坏性 | 步骤 | 验证 / 回滚 |
| --- | --- | --- | --- | --- |
| `runbooks/inspect-market-query.yaml` | 只读排查行情查询服务 / low | 否 | 3 步：`k8s.get_rollout` → `http.check /healthz` → `http.check /quote?symbol=600519.SH` | 验证 1 步；无回滚 |
| `runbooks/open-maintenance-page.yaml` | 为行情服务打开 Nginx 维护页 / medium | 是 | 2 步：`nginx.enable_maintenance` → `http.check /healthz` | 验证 2 步（`/healthz`、`/quote?symbol=600519.SH`）；回滚 1 步 `nginx.disable_maintenance` |
| `runbooks/rollback-market-query.yaml` | 回滚行情查询服务到上一版本 / high | 是 | 3 步：`k8s.get_rollout` → `k8s.rollout_undo` → `http.check /healthz` | 验证 2 步（`/healthz`、`/quote?symbol=600519.SH`）；回滚 1 步 `nginx.enable_maintenance` |

### 3.4 生成计划时的校验

1. 事故存在且未恢复（`incident_not_resolved`）；
2. `service_in` 与事故服务匹配；`alertname_in` 与事故告警的 `alertname` 有交集；
3. 预案 `name` 存在且当前文件 `sha256` 与库中记录一致（`runbook_changed` 兜底）；
4. 同一事故对同一预案存在进行中的计划时，拒绝重复生成（`already_requested`/前置校验）；
5. 成功后写 `runbook_runs`（含 `snapshot_json` 与 `snapshot_sha256`）、审计 `runbook.planned`、时间线 `runbook_planned`，页面 `notice=plan_created`。

## 4. 处置计划状态机

```text
planned ──提交审批──▶ pending_approval ──达到 quorum──▶ approved ──发起执行──▶ execution_requested
                          │                                  │
                          ├─ 任一审批人驳回 ─▶ rejected       ├─ 超过执行窗口 ─▶ expired
                          └─ 超过审批窗口 ─▶ expired（读取/操作时惰性判定）
```

- 状态集合：`planned`、`pending_approval`、`approved`、`rejected`、`execution_requested`（另有惰性 `expired`）。
- 审批窗口：`requested_at + APPROVAL_TTL_SECONDS`（默认 1800 秒）；到期后投票/查看都会判过期并写 `runbook.expired` 审计与 `runbook_expired` 事件。
- 执行窗口：最后一次通过后 `approved_at + APPROVAL_TTL_SECONDS`；发起执行请求须在窗口内。
- `execution_requested` 只是「已请求执行」；审批与冻结 **不**真正操作 K8s/Nginx，也不发 MQ；执行器消费该状态并回写执行/验证结果。
- 审批记录写入 `runbook_approvals`（`UNIQUE(run_id, approver)`），同一人重复投票返回 409 `duplicate_approval`。
- 页面/API 错误码（`RunbookError.code`；API `detail` 形如 `code: message`，页面以 `?notice=<code>` 回显）：

| code | HTTP | 触发场景 |
| --- | --- | --- |
| `incident_not_found` | 404 | 事故不存在 |
| `runbook_not_found` / `runbook_run_not_found` | 404 | 预案/计划不存在 |
| `runbook_unavailable` | 409 | 预案当前不可用（前置条件不满足等） |
| `runbook_changed` | 409 | 预案文件与快照摘要不一致 |
| `precondition_failed` | 409 | 生成计划时前置条件未通过 |
| `already_requested` | 409 | 已有进行中的计划 / 重复请求 |
| `self_approval_forbidden` | 403 | 发起人/生成人审批自己的计划 |
| `duplicate_approval` | 409 | 同一审批人重复投票 |
| `approval_required` | 409 | 未通过审批就请求执行 |
| `approval_expired` | 409 | 审批/执行窗口已过期 |
| `freeze_blocked` | 409 | 执行阶段复核：已通过审批的破坏性计划仍处冻结窗口（交易时段或人工冻结）且未携带 break-glass |
| `break_glass_reason_required` | 409 | 冻结窗口内提交破坏性计划，但未填写 break-glass 原因 |
| `run_no_generation_failed` | 500 | 计划编号生成冲突（重试） |

## 5. 交易时段冻结与 break-glass

实现位置：`app/services/change_window.py`（纯函数 + 数据库覆盖表）、`runbook_workflow.py`（提交/执行时复核）、`app/api/config.py`（覆盖管理 API）。

### 5.1 自动冻结规则

- 时区固定为 **CST（UTC+8）**，不做夏令时/节假日日历；
- 周一至周五：`09:15–11:30`、`13:00–15:00` 两个交易时段；区间为 `[start, end)`（含起点不含终点）；
- 交易时段内，`destructive: true` 的计划：生成计划仍允许（dry-run 不改变状态），但**提交四眼审批**必须填写 break-glass 原因（否则 `break_glass_reason_required`）；**请求执行**阶段若仍处冻结窗口且未携带 break-glass，则被 `freeze_blocked` 拒绝；
- 非破坏性预案（如只读排查）不受冻结影响；
- 非交易时段（含周末）默认不冻结。

### 5.2 人工覆盖（管理员）

`freeze_overrides` 以 `effective_date`（CST 日期）为主键：

| mode | 含义 | 生效范围 |
| --- | --- | --- |
| `force_frozen` | 全天冻结 | 该自然日任何时间都按冻结处理（含非交易时段） |
| `force_open` | 不冻结 | 该自然日任何时间都不冻结（含交易时段） |

- 覆盖优先于自动规则；管理员在 `/approvals#change-window` 表单或 `POST /runbooks/change-window/override` 设置，`POST /runbooks/change-window/clear` 清除；
- 每次设置/清除写审计 `config.change_window_override` / `config.change_window_clear`；
- 审批队列页展示当前状态、当前时段、下一次切换时间（如「今日 11:30 (CST) 解除冻结」）、未来 14 天覆盖列表；
- 覆盖按日期生效，不改变历史计划的快照；执行时**再次**按当前冻结状态复核。

### 5.3 紧急放行（break-glass）

- 冻结窗口内提交破坏性计划时，必须在「BREAK-GLASS 原因」中填写原因（≤300 字，非空，否则 `break_glass_reason_required`）；提交后计划带 `break_glass=true` 标记，审批与执行阶段均可见；
- break-glass 计划在冻结窗口内仍可提交/执行，但计划页、审批卡、档案与审计中会持续标记「Break-glass 是 + 原因」；
- 审批仍需 2 名审批人（发起人不能审批）；执行前复核冻结窗口：若已解冻或携带 break-glass 则放行，否则 `freeze_blocked`；
- 设计取舍：break-glass 仍是「一人发起、双人审批、全程留痕」，不是绕过审批的后门。

## 6. 数据模型（`sql/003_m3_runbooks.sql`）

| 表 | 用途 | 关键字段 |
| --- | --- | --- |
| `users` | 业务账号（值班员/审批人/管理员） | `username` 唯一、`role`、`display_name`、`password_hash`、`is_active` |
| `runbook_runs` | 处置计划与审批/执行状态 | `run_no` 唯一、`incident_id`/`incident_no`、`runbook_name/title/version`、`risk`、`destructive`、`break_glass`、`break_glass_reason`、`status`、`snapshot_json`、`snapshot_sha256`、`plan_json`、`created_by/requested_by/approved_at/...`、`approval_expires_at`、`execution_expires_at`、`rejected_by/at/reason`、`execution_requested_by/at/note`、`expired_at` |
| `runbook_approvals` | 审批投票 | `run_id`（FK CASCADE）、`approver`、`decision`、`note`、`created_at`、`UNIQUE(run_id, approver)` |
| `freeze_overrides` | 人工冻结覆盖 | `effective_date`（PK）、`mode`、`note`、`updated_by`、`updated_at` |

迁移：`scripts/migrate.py` 自动执行 `sql/001`、`002`、`003`（MySQL）；SQLite 本地用 `scripts/init_db.py`（`create_all`）。ORM 定义在 `app/models.py`。

## 7. 页面与交互

| 路由 | 页面 | 关键内容 |
| --- | --- | --- |
| `/` | 事故值班台 | 顶部冻结状态 chip（交易时段冻结中/不冻结/全天冻结）；有待审批计划时显示队列横幅「N 份处置计划等待审批…（quorum/ttl_minutes）」；导航「审批队列」带待审批数量徽标；手机端横向导航 |
| `/incidents/{id}` | 事故详情 | 新增「处置预案」面板：3 张预案卡（风险、只读/破坏性、前置条件逐条 ✓/✗、步骤/验证/回滚计数、生成 dry-run 计划按钮；破坏性按钮带二次确认；审批人/无权限角色看不到按钮）；「本事故的处置计划」列表（状态、已批 N/M、进入计划） |
| `/runbooks` | 处置预案库 | 当前冻结窗口条；3 个预案卡（sha256、前置条件、爆炸半径、步骤/验证/回滚、快照 YAML 折叠）；最近计划表；「去值班台选择事故」入口 |
| `/runbook-runs/{id}` | 处置计划详情 | 状态卡；5 步流程条（生成计划 → 提交审批 → 四眼审批 → 请求执行 → K8s/Nginx 执行与验证回写/执行器）；按角色与状态渲染的处置区（提交四眼审批 / 通过·驳回 / 请求执行 / 已闭环说明 / 冻结关闭说明）；爆炸半径、前置条件、步骤清单、验证步骤、回滚步骤、原始快照；四眼进度与投票记录；时间线；审计存证；计划档案 |
| `/approvals` | 审批队列 | 统计四格；「等待审批」卡（进度条、投票、截止时间、进入审批/查看计划）；「已通过·等待执行请求」卡（冻结提示或可执行按钮）；历史计划表；「变更冻结窗口」面板（状态、规则、下次切换、管理员覆盖表单、覆盖列表与清除）；审批与冻结说明 |

交互细节：表单 POST 均走 303 重定向 + `?notice=<code>`，刷新不会重复提交；`data-confirm` 对破坏性计划生成与「直接标记恢复」弹出确认；移动端（≤760px）审批队列历史表、预案库最近计划表改为卡片布局，无横向溢出；CSP 仍为严格自源，无内联脚本/样式。

## 8. 本地验证记录（2026-12-24，Windows，无 Docker daemon）

### 8.1 测试

```text
.\.venv\Scripts\python.exe -m pytest -q
48 passed, 1 warning in 24.36s
# 2026-12-25（固定演示凭据后）：51 passed, 1 warning in 25.87s
.\.venv\Scripts\python.exe scripts\validate_runbooks.py
3 个预案校验通过（inspect-market-query / open-maintenance-page / rollback-market-query）
.\.venv\Scripts\python.exe -m pip ...  # 无需新依赖；PyYAML 已在 requirements.txt
```

覆盖：`tests/test_m3.py`（Runbook DSL 校验、冻结窗口纯函数、计划生成与前置条件、四眼/自审/重复投票、驳回/过期、break-glass、API 角色边界、页面 200 与关键文案）、`tests/test_auth.py`（登录/会话/审计/安全头，已按多角色更新）、`tests/test_m1.py` / `test_m2.py`（回归）。

### 8.2 本地 14 步 smoke

```powershell
# 本地：SQLite + memory 会话/去重/MQ，uvicorn 127.0.0.1:8000
.\.venv\Scripts\python.exe scripts\init_db.py
.\.venv\Scripts\python.exe scripts\seed_users.py --demo --out deploy\demo_users.txt
$env:DUTYFLOW_ADMIN_PASSWORD='<opsadmin 密码>'; $env:BASE_URL='http://127.0.0.1:8000'
.\.venv\Scripts\python.exe scripts\smoke_m3.py --demo-users deploy\demo_users.txt
```

结果：14/14 通过，`SMOKE PASSED`（run=20261224024117；事故 A `INC-20261224-7F14C5`；计划 `RB-20261224-ED872B`；四眼 1/2→2/2；自审 403；break-glass 提交→驳回→execute 409；审计链 `valid=true`；清除覆盖恢复自动；登出后旧 Cookie 被拦）。

### 8.3 本地浏览器验证（Edge headless + CDP，`.preview/capture-m3.mjs`）

- 11 张截图在 `docs/evidence/ui/`：`m3-login-desktop`、`m3-console-desktop`、`m3-console-mobile`、`m3-incident-desktop`、`m3-runbooks-desktop`、`m3-run-pending-desktop`、`m3-run-pending-mobile`、`m3-run-approved-desktop`、`m3-approvals-desktop`、`m3-approvals-admin-desktop`、`m3-approvals-mobile`；
- 角色切换实测：`oncall`（值班员）→ `approver2`（审批人）→ `opsadmin`（管理员）；审批人/管理员看到的按钮、审批卡、覆盖表单符合权限矩阵；
- 关键检查：桌面 `sw=cw=796`、移动端 `sw=cw=390`、表格 wrap `360/360` 无横向溢出；`consoleIssues=[]`、`failedRequests=[]`；
- 修复记录：① 演示数据事故标题重复（seed 的 summary 去前缀）；② 已通过但冻结的计划不再显示「请求执行」表单，改为关闭说明；③ 审批队列历史表/最近计划表移动端卡片化；④ 管理员覆盖下拉完整显示「全天冻结/不冻结」；⑤ 登录页隐藏 Edge 原生密码显示按钮（`::-ms-reveal`），只保留页面自己的眼睛开关（2026-12-25，`app.css?v=8`）。

## 9. 配置清单（`.env` 新增/变更）

```dotenv
# 本阶段新增（缺省值即可运行；如需调整再写入 .env）
APPROVAL_TTL_SECONDS=1800      # 审批/执行窗口，60–86400
APPROVAL_QUORUM=2              # 通过所需审批人数，1–3
```

- 演示/业务账号：`users` 表；明文只写入 `deploy/demo_users.txt`（600，已 gitignore）；默认**固定密码**：`seed_users.py --demo` 与 `m3_prepare.sh` 会复用该文件已有密码，只在文件不存在时随机生成一次；需要轮换时显式 `--rotate`（或先编辑文件自定义密码再重跑）；
- 管理员：沿用 `.env` 的 `ADMIN_USERNAME` / `ADMIN_PASSWORD_HASH`（`opsadmin`）；不再写 `users` 表；
- 新增依赖：无（`PyYAML` 此前已随告警与通知加入 `requirements.txt`）；
- `Dockerfile` 增加 `COPY runbooks ./runbooks`；`docker-compose.yml` 增加 `APPROVAL_TTL_SECONDS` / `APPROVAL_QUORUM` 两个环境变量；无需新增服务。

## 10. 云主机更新与验收（在 `47.106.37.90` 执行）

### 10.1 更新代码

```bash
cd /opt/dutyflow
git status --short
mkdir -p /opt/dutyflow-backup
mv docs/evidence/M2-* /opt/dutyflow-backup/ 2>/dev/null || true   # 上次验收生成、尚未入库的文件
git fetch https://github.com/2088194197-boop/dutyflow.git main
git merge --ff-only FETCH_HEAD
git log --oneline -1
```

若 merge 仍报 `untracked working tree files would be overwritten`，把提示的文件移到 `/opt/dutyflow-backup/` 后重试。

### 10.2 重建并启动（先构建，再迁移/建账号）

```bash
docker compose up -d --build      # 重建 app/notifier 镜像（带 sql/003、runbooks/、seed_users.py）
docker compose restart nginx      # app 重建后 nginx 需要重新解析 upstream，否则 502
bash scripts/m3_prepare.sh        # 迁移 003 + 复用/生成演示账号（默认不轮换）+ 拷回 deploy/demo_users.txt
cat deploy/demo_users.txt         # 查看 oncall / approver1 / approver2 的固定密码（勿外发）
```

> 顺序很重要：`m3_prepare.sh` 在 **app 容器内** 执行 `migrate.py` 与 `seed_users.py`，旧镜像没有 003 与 seed 脚本，必须先 `up -d --build`。
>
> **固定演示密码**：`deploy/demo_users.txt` 是演示账号密码的唯一来源。想自定义一组固定密码：先把该文件改成 `oncall=...`、`approver1=...`、`approver2=...` 三行（每行 ≥12 位，避免空格/引号），再执行 `bash scripts/m3_prepare.sh`；之后无论重跑多少次都复用同一组、不会轮换。需要重新随机：`bash scripts/m3_prepare.sh --rotate`（会覆盖该文件，先备份旧值）。

### 10.3 端到端验收（约 1–2 分钟）

```bash
python3 scripts/smoke_m3.py
# 提示输入控制台管理员 opsadmin 的密码（不回显）；也可 DUTYFLOW_ADMIN_PASSWORD 传入（注意 shell history）
```

预期：14 步逐项 `[n/14] ... ok`，最后 `SMOKE PASSED`。脚本会临时设置「今天不冻结」覆盖并在结束前清除，最终回到自动规则（工作日上午 → 交易时段冻结中）。

### 10.4 浏览器验收（人工 / 截图）

准备：`cat deploy/demo_users.txt` 拿三个演示账号（固定密码；`m3_prepare.sh` 默认复用、不轮换）；管理员 `opsadmin` 用既有密码。建议按下面顺序截 4–6 张图存 `docs/evidence/ui/cloud-m3/`：

1. **管理员 `opsadmin` 登录**：`/approvals` → 变更冻结窗口 → 日期保持今天 → 模式选「不冻结」→ 填备注（如「审批与冻结验收：临时放开执行窗口」）→ 写入覆盖；顶部 chip 变为「不冻结」；
2. **值班员 `oncall` 登录**：值班台可见冻结 chip、待审批横幅（若已有计划）、导航徽标；点开一条 `open` 事故 → 「可执行预案」3 张卡 → 对「回滚行情查询服务到上一版本」点「生成处置计划 dry-run」→ 计划页（爆炸半径、步骤、验证、回滚）→ 点「提交四眼审批」→ 状态「待审批 0/2」；
3. **审批人 `approver1` 登录**：`/approvals` 看到等待审批卡片（进度 0/2）→ 进入审批 → 填写意见 → 通过；
4. **审批人 `approver2` 登录**：同一计划 1/2 → 通过 → 状态变为「已通过 2/2」；
5. **管理员 `opsadmin` 登录**：`/approvals` → 把今日覆盖改为「全天冻结」→ 写入覆盖；
6. **值班员 `oncall` 登录**：打开该计划，应显示「审批已通过，等待解冻后执行」「冻结窗口生效，不能请求执行」「等待解冻或 break-glass 放行」，且不出现「请求执行」表单 → 截图；计划状态仍是「已通过 2/2」；
7. **管理员 `opsadmin` 登录**：`/approvals` → 今日覆盖改为「不冻结」→ 写入；切回 `oncall` 刷新计划页 → 出现「请求执行」表单 → 填写执行说明 → 请求执行 → 状态「已请求执行」→ 截图；
8. **管理员 `opsadmin` 登录**：`/approvals` → 人工覆盖列表对今天点「清除覆盖」→ 回到自动判定（工作日上午 → 交易时段冻结中，非交易时段 → 不冻结）；截图审批队列与冻结窗口；
9. 手机宽度（约 390px）打开 `/approvals` 与任一计划页，确认无横向溢出、按钮整行、历史表卡片化。

说明：破坏性预案在冻结窗口内「提交审批」会被要求填写 break-glass 理由（`break_glass_reason_required`），所以步骤 1 先用「不冻结」打开窗口，再演示审批与执行；步骤 5–7 展示「已通过但冻结 → 不能请求执行」的硬门禁。可选额外演示：在冻结窗口下 `oncall` 重新生成一份破坏性计划 → 在计划页的「BREAK-GLASS 原因」中填写理由 → 提交审批（按钮显示「提交审批（break-glass）」）→ 审批人通过 → 即使仍处冻结窗口也可直接请求执行（`break_glass=true` 留痕）；或管理员设「全天冻结」后 `oncall` 提交审批不填原因，观察被 `break_glass_reason_required` 拦截。

### 10.5 证据归档

```bash
cd /opt/dutyflow
mkdir -p docs/evidence
docker compose ps > docs/evidence/M3-compose-ps.txt
curl -sS http://127.0.0.1:8080/healthz | tee docs/evidence/M3-healthz.json; echo
curl -sS http://127.0.0.1:8080/readyz | tee docs/evidence/M3-readyz.json; echo
docker compose exec -T app python scripts/validate_runbooks.py | tee docs/evidence/M3-runbooks-validate.txt
docker compose exec -T app python scripts/seed_users.py --list | tee docs/evidence/M3-users.txt
docker compose logs --tail=120 app > docs/evidence/M3-app-log.txt
```

把 `M3-smoke.txt` 留给第 10.3 步：`python3 scripts/smoke_m3.py 2>&1 | tee docs/evidence/M3-smoke.txt`。
截图存 `docs/evidence/ui/cloud-m3/`（本地浏览器直接保存即可，或回传聊天由助手归档）。
回传：`scp "root@47.106.37.90:/opt/dutyflow/docs/evidence/M3-*" "D:\dsh\dutyflow\docs\evidence\"`。

### 10.6 回滚

```bash
# 仅回滚应用代码（数据库保留；003 新增表无副作用；既有告警数据不受影响）
git checkout d7b29cc -- . 2>/dev/null || true   # 或 git reset --hard d7b29cc 后 docker compose up -d --build
# 回滚后同样需要 docker compose restart nginx
```

清理演示账号：`docker compose exec -T app python scripts/seed_users.py --list` 查看；删除演示账号可在容器内用 SQL 或后续管理命令处理（审批与冻结阶段不提供删账号 CLI，演示环境可直接保留）。

### 10.7 云端验收结果（2026-12-25）

- 云上版本 `931597f`（`app.css?v=8`，9 服务、迁移 001–003）；演示账号固定密码（`deploy/demo_users.txt`）可用，`m3_prepare.sh` 默认复用不轮换；
- 用户在浏览器完成 9 步人工验收（无截图，数据与审计记录佐证：事故 `#7 INC-20261225-4F16CF` 上的 `#5 RB-20261225-0200B4` 已请求执行、`#3` 被驳回、覆盖已清除）；
- 助手用无头 Edge 直连公网重放完整流程并补 12 张截图（`docs/evidence/ui/cloud-m3/cloud-m3-01..12-*.png` + `capture-report.json`）：覆盖前冻结 → 写入「不冻结」→ 生成计划 `#6 RB-20261225-F6F40A`（事故 `#1`）→ 0/2 → approver1 1/2 → approver2 2/2 → oncall 请求执行 → 清除覆盖恢复自动冻结 → 值班台 7 条事故（4 open/1 ack/2 resolved）→ 预案库 3 卡；consoleIssues=[]、failedRequests=[]；
- 收尾复核：`audit/verify` → `valid=true entries=115`；`change-window` frozen=true / override=null；待审批与待执行计划 0；
- 终端证据：`M3-smoke.txt`（14/14 `SMOKE PASSED`，run=20261225015249，entries=51）、`M3-compose-ps.txt`（9 服务 Up）、`M3-healthz.json` / `M3-readyz.json`、`M3-runbooks-validate.txt`（3 预案 sha256 与本地一致）、`M3-users.txt`（3 个演示账号 active）、`M3-app-log.txt`（120 行无 error）均已回传归档到 `docs/evidence/`；完整记录见 [evidence/M3-cloud-acceptance.md](evidence/M3-cloud-acceptance.md)。

## 11. 排障表

| 现象 | 原因 / 处理 |
| --- | --- |
| `m3_prepare.sh` 报 `No such file or directory: scripts/seed_users.py` 或迁移只显示 001/002 | 在旧镜像上执行了脚本；先 `docker compose up -d --build` 再重跑 |
| `m3_prepare.sh` 报 `No module named app` | 在仓库根 `/opt/dutyflow` 外执行；脚本自身会 `cd` 到仓库根，确认 `.env` 存在 |
| 页面 502 | app 重建后未重启 nginx；`docker compose restart nginx` |
| 登录演示账号 401 | 以当前 `deploy/demo_users.txt` 为准（`m3_prepare.sh` 默认复用、不轮换；若手动改密或执行过 `--rotate`，以最新文件为准）；确认 `seed_users.py --list` 中账号 `ACTIVE=yes` |
| 提交审批返回 409 `break_glass_reason_required` / 执行返回 409 `freeze_blocked` | 当前处于交易时段（或人工全天冻结）：提交审批时填写「BREAK-GLASS 原因」，或管理员在 `/approvals` 设「不冻结」；执行时等待解冻 / 由管理员放开覆盖，或重新提交带 break-glass 原因的计划 |
| 审批按钮不可见/403 `self_approval_forbidden` | 发起人/生成人不能审批自己的计划；换另一名审批人（或管理员） |
| 409 `duplicate_approval` | 同一审批人只能投一票 |
| 409 `approval_expired` | 审批/执行窗口（默认 30 分钟）已过；重新生成计划并提交 |
| 计划页提示「预案已变化」 | 修改了 `runbooks/*.yaml` 但未重启 app，或计划生成后预案被改；重启 app 后重新生成计划 |
| 审计链校验失败 | 先查 `GET /api/v1/audit/verify`（需登录）；不要手工改库；审批与冻结测试已覆盖篡改检测 |
| 页面样式仍是旧版 | 基模板已升级 `?v=8`；强制刷新（Ctrl+F5）；若云上仍是 v7，说明未重建 app（`git log --oneline -1` 应 `931597f`） |
| `smoke_m3.py` 报冻结状态不符 | 可能上一次运行中途失败留下了今天的覆盖；重新运行（脚本会重新覆盖并在结束时清除），或管理员在 `/approvals` 清除覆盖 |

## 12. 已知限制

1. **只做计划与审批，不做真实执行**：`execution_requested` 之后的 K8s/Nginx 动作、验证回写、失败重试与补偿全部留给 执行器；当前步骤只是 dry-run 展示。
2. **Runbook 事件不发 MQ**：notifier 仍只消费 `incident.created/acknowledged/resolved`；计划/审批/执行请求只进事故/计划时间线与审计链。
3. **无 CSRF token**：沿用 HttpOnly + SameSite=Lax 会话与 303 表单流；跨站 POST 风险靠 SameSite 缓解，登录后仍应仅用于演示/内网。
4. **无登录限速/锁定**：PBKDF2 600k 提高暴力成本，但未做 IP 限速与失败锁定。
5. **审批过期惰性判定**：超过窗口的状态在实际读取或操作时才标记 `expired`，不是后台定时器。
6. **冻结日历固定**：仅周一至周五两个交易时段，不含法定节假日/临时休市；时区固定 CST。
7. **break-glass 为单人事先声明 + 双人审批**：没有事后复核工单；审批人仍须 2 人。
8. **角色管理无界面**：账号由 `seed_users.py` CLI 维护；无删除/停用 UI；无 LDAP/SSO。
9. **Runbook 加载为启动时缓存**：改 YAML 需重启 app；无版本库/灰度发布。
10. **单机部署**：MySQL/Redis/RabbitMQ/Prometheus/Alertmanager 均为单实例；无高可用。

## 13. 后续演进（执行器与回放）

- 实现执行器：`execution_requested` 的计划由执行器消费（K8s `rollout undo` / Nginx 维护页切换），执行前复核冻结与审批窗口；
- 执行结果与验证步骤回写：执行日志、验证结果、失败重试与自动化回滚；
- 将真实 K8s（本地 3 台 Rocky kubeadm 或云上单节点 k3s）纳入部署；`market-query-svc` 从 Compose 迁移到 K8s，Nginx 维护页由配置生成/重载；
- 审计链记录执行动作与执行者（`runner`），计划详情页展示执行记录；
- 之后 回放与复盘：事故回放、复盘报告与证据包导出。

## 14. 文件清单（本阶段新增/改动）

```text
新增
  app/runbooks.py                     Runbook DSL 模型、加载、校验与白名单
  app/services/users.py               角色、Principal、authenticate/resolve_session/create_user
  app/services/change_window.py       交易时段冻结、覆盖、状态文案
  app/services/runbook_workflow.py    计划/审批/驳回/执行请求/过期状态机
  app/api/runbooks.py                 Runbook/计划/审批 API
  app/api/config.py                   变更冻结窗口 API（admin）
  runbooks/inspect-market-query.yaml
  runbooks/open-maintenance-page.yaml
  runbooks/rollback-market-query.yaml
  sql/003_m3_runbooks.sql             users / runbook_runs / runbook_approvals / freeze_overrides
  scripts/seed_users.py               演示账号与单账号维护、凭据文件
  scripts/validate_runbooks.py        预案校验 + sha256
  scripts/smoke_m3.py                 14 步端到端验收（仅标准库）
  scripts/m3_prepare.sh               云端迁移 + 演示账号 + 拷回凭据
  templates/runbooks.html             处置预案库
  templates/runbook_run.html          处置计划详情（审批/执行/审计）
  templates/approvals.html            审批队列 + 冻结窗口
  tests/test_m3.py                    审批与冻结测试
  docs/RUNBOOK-APPROVAL.md         本文档
  docs/evidence/ui/m3-*.png           11 张本地验收截图
改动
  app/config.py                       APPROVAL_TTL_SECONDS / APPROVAL_QUORUM
  app/models.py                       User / RunbookRun / RunbookApproval / FreezeOverride
  app/sessions.py                     resolve(sid) 返回 (username, fp)，由 users 层做账号/角色校验
  app/api/incidents.py                ack/resolve 增加角色校验（operate）
  app/webmeta.py                      actor 取自登录会话
  app/main.py                         多角色会话、页面/表单路由、runbooks/approvals 页面、notice 与标签
  templates/console_base.html         导航：值班台/处置预案/审批队列/审计链 + 移动端导航 + 角色显示
  templates/index.html                冻结 chip、待审批横幅、审批与冻结备忘
  templates/incident.html             可执行预案面板、本事故计划、审批与冻结文案
  templates/login.html                多角色登录文案、页脚 审批与冻结
  app/static/app.css                  审批与冻结页面样式 + 移动端卡片化
  templates/base.html                 资源版本 ?v=7
  Dockerfile                          COPY runbooks ./runbooks
  docker-compose.yml                  APPROVAL_TTL_SECONDS / APPROVAL_QUORUM
  .env.example / .gitignore           审批与冻结配置说明；忽略 deploy/demo_users.txt
  tests/conftest.py / test_auth.py / test_m2.py   多角色与审批与冻结回归适配
  README.md / README.md         状态、架构、API、数据模型与路线图更新
```
