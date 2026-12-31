# 执行器：K8s/Nginx 真实执行器、RBAC 与并发安全

> 状态：**已实现并完成云端验收（2026-12-28）**；本地 `pytest` 141 passed、本地 14 张界面截图审阅通过；云上 `109ac6b`（Compose 控制面 + 单节点 k3s 执行面）通过 `m4_k8s_prepare.sh` PASS=16 FAIL=0、`smoke_m4.py` 10/10 `SMOKE PASSED` 与 20 步公网 UI 重放，记录见 [evidence/M4-cloud-acceptance.md](evidence/M4-cloud-acceptance.md)，当天 E1–E11 故障复盘见 [CLOUD-INCIDENT-REVIEW.md](CLOUD-INCIDENT-REVIEW.md)。
>
> 关联文档：[审批与冻结：Runbook DSL、四眼审批与交易时段冻结](RUNBOOK-APPROVAL.md)、[k3s 部署与运维手册](K3S-INSTALL.md)、[告警与通知：告警与值班状态机](ALERT-ACTION.md)、[执行器云端验收记录](evidence/M4-cloud-acceptance.md)、[执行器上云故障复盘](CLOUD-INCIDENT-REVIEW.md)、[README](../README.md)。

---

## 1. 这一阶段解决了什么

审批与冻结结束时，值班员可以生成 dry-run 计划、完成四眼审批并「请求执行」，但执行请求只是落库状态 `execution_requested`，**并没有真的碰 K8s 或 Nginx**。执行器把最后一公里补上：

- 执行请求由 **k3s 内的独立执行器**异步领取，按审批时固化的快照逐步执行，**只允许白名单动作与固定爆炸半径**（namespace `dutyflow`、deployment/upstream `market-query-svc`）；
- 执行结果、每步耗时、验证样本、失败原因与回滚记录全部回写 MySQL（`runbook_run_steps` + `runbook_runs`）、时间线与审计链；
- 验证不通过时**自动执行回滚步骤止损**（`rolled_back`），回滚失败才落 `failed` 并提示人工介入；
- 审批/执行请求/执行器的并发由 **DB 行锁（`SELECT ... FOR UPDATE`）+ Redis 运行锁 + 条件 UPDATE** 兜住；
- 审计链追加引入 `audit_chain_state` 单行状态与 `FOR UPDATE`，20 线程并发压测下不分叉、不丢尾。

验收锚点：真实告警（K8s 里的 `market-query-svc` 坏版本）→ 建单 → `rollback-market-query` 计划 → 双人审批 → 并发两次执行请求只成功一次 → 执行器回滚到 `v1-good` → 验证通过 → 再次制造「回滚到坏版本」的故障演练 → 验证失败 → 自动打开 Nginx 维护页（`rolled_back`）→ 用 `close-maintenance-page` 恢复入口 → 审计链 `valid`。

## 2. 运行架构：Compose 控制面 + k3s 执行面

执行器采用「**控制面留 Compose、执行面进 k3s**」的混合部署（README 中「卡住时的回退」路线，已验证可行）：

```text
公网浏览器 / 值班员
  ├─ http://47.106.37.90:8080  → Compose nginx → app:8000（控制台 / API / 审批 / 审计）
  └─ http://47.106.37.90:30080 → k3s NodePort → market-entry(nginx+reloader) → market-query-svc:9102
                                                     │ 维护模式：503 + 维护页（reloader 每 2s 同步 ConfigMap）
Compose 数据面：MySQL 8.0 (10.0.2.1:3306)、Redis 7 (10.0.2.1:6379)、RabbitMQ (127.0.0.1:5672)
k3s（单节点，namespace dutyflow）：
  - Deployment market-query-svc  (NodePort 30002，仅内网/本机；APP_VERSION=v1-good)
  - Deployment market-entry      (NodePort 30080；nginx:1.27-alpine + reloader sidecar；ConfigMap market-entry-conf)
  - Deployment executor          (python -m app.executors.worker --loop；SA dutyflow-executor)
Prometheus（Compose，127.0.0.1:9090）额外抓取 10.0.2.1:30002（job market-query-k8s）
```

| 组件 | 位置 | 端口 | 暴露 | 作用 |
| --- | --- | --- | --- | --- |
| app（FastAPI 控制台/API） | Compose | 8000（仅 compose 内网） | 经 nginx `:8080` | 建单、审批、冻结、审计；`execute` 只落 `execution_requested` |
| mysql / redis / rabbitmq | Compose | **10.0.2.1**:3306 / **10.0.2.1**:6379 / 127.0.0.1:5672 | 仅 VPC 私网 / 本机 | 数据面；executor 走 `10.0.2.1` 访问 MySQL/Redis |
| market-query-svc | k3s Deployment | 9102 / NodePort 30002 | 仅内网/本机（安全组不放行） | 被测行情服务；可被 `kubectl set env` 切版本/延迟 |
| market-entry | k3s Deployment | 80 / **NodePort 30080** | **公网（安全组放行 30080）** | 行情统一入口；normal 反代 9102，maintenance 返回 503 维护页 |
| executor | k3s Deployment | 无 | 无 | 轮询 `execution_requested`，领取并执行计划；只 patch Deployment / ConfigMap |
| prometheus / alertmanager | Compose | 127.0.0.1:9090 / 9093 | 仅本机 | 采集 Compose 与 k3s 两处 `/metrics`，触发/恢复告警 |
| notifier | Compose | 无 | 无 | 告警与通知通知消费者（执行器未扩展 MQ 事件） |

为什么不全进 K8s：云主机只有 4C8G，数据面（MySQL/Redis/RabbitMQ）+ Prometheus + Alertmanager + 控制面已经占了大部分内存；**把「执行面」迁进 k3s 已足够证明 K8s 能力**（Deployment/Service/ConfigMap/Secret/SA/RBAC/NodePort/rollout undo/维护页），同时保留 Compose 的稳定回退路径。唯一跨边界是私网 `10.0.2.1` 上的 MySQL/Redis（安全组绝不放行 3306/6379）。

## 3. Runbook DSL 扩展与 4 个预案

- `http.check` 新增可选参数：`max_duration_ms`（50–30000，响应耗时超过阈值即失败）、`attempts`（1–10，默认 1）、`interval_ms`（0–5000，默认 500）；未知参数仍拒绝；
- `ALLOWED_HTTP_PREFIXES` 增加 `http://market-entry/`（仅内部入口，用于验证维护页 503/200）；
- 新增第 4 个预案 `runbooks/close-maintenance-page.yaml`（中风险、破坏性、3 步）：`nginx.disable_maintenance` → 验证入口 200 → 验证 `/quote` 恢复（`max_duration_ms: 800`）；验证项与回滚（失败则重新打开维护页）齐全；
- 既有 3 个预案补齐验证与参数：

| 预案 | 风险/破坏性 | 步骤 | 验证（关键项） | 回滚 |
| --- | --- | --- | --- | --- |
| `inspect-market-query` | low / 只读 | get_rollout → /healthz → /quote | /healthz | 无（非破坏性） |
| `open-maintenance-page` | medium / 破坏性 | enable_maintenance → /healthz | 入口 503 且含维护页、/healthz 200 | disable_maintenance |
| `rollback-market-query` | high / 破坏性 | get_rollout → rollout_undo(previous, wait_ready) → /healthz | /healthz 200、`/quote` 200 且 ≤800ms（3 次，间隔 1s） | enable_maintenance（回滚验证中提示） |
| `close-maintenance-page` | medium / 破坏性 | disable_maintenance → 入口 200 → /quote ≤800ms | 入口 200、/quote ≤800ms | enable_maintenance（重新维持维护页） |

动作白名单不变：`k8s.get_rollout`、`k8s.rollout_undo`、`nginx.enable_maintenance`、`nginx.disable_maintenance`、`http.check`；`namespace=dutyflow`、`deployment/upstream=market-query-svc` 硬编码校验；`scripts/validate_runbooks.py` 校验 4 个 YAML 并输出 `sha256`。

## 4. 执行器：状态机与异步流程

计划状态机（审批与冻结基础上增加执行段）：

```text
planned ──request-approval──▶ pending_approval ──(quorum)──▶ approved ──execute──▶ execution_requested
                                  │ rejected                              │ freeze_blocked / approval_expired
                                  ▼                                      ▼
                               rejected / expired                  expired（超执行窗口）
execution_requested ──worker 领取──▶ executing ──▶ verifying ──▶ succeeded
                                              │            │
                                              └────────────┴──▶ rollback 步骤 ──▶ rolled_back（验证失败且回滚成功）
                                                                             └──▶ failed（回滚失败或无回滚定义）
```

- `POST /api/v1/runbook-runs/{id}/execute`（或页面表单）只做状态校验、行锁与 `approved → execution_requested` 的 CAS，写 `runbook.execution_requested` 审计与 `runbook_execution_requested` 时间线事件，立即返回 `200`（不再同步执行）；
- 执行器 `python -m app.executors.worker --loop`（k3s Deployment `executor`，replicas=1，Recreate）每 `EXECUTOR_POLL_SECONDS`（默认 2s）轮询：
  1. `expire_stale_runs`：把超过 `execution_expires_at` 的 `execution_requested` 标 `expired`（审计 `runbook.expired`）；
  2. 取候选 → `acquire_run_lock`（Redis `dutyflow:executor:lock:<run_id>`，TTL 120s，`SET NX EX`）；拿不到锁跳过；
  3. 条件 `UPDATE runbook_runs SET status=executing, execution_started_at=now, execution_attempts=execution_attempts+1 WHERE id=? AND status=execution_requested`，rowcount=1 才算领取成功；
  4. `execute_claimed_run`：先把快照里的步骤/验证/回滚物化为 `runbook_run_steps`，随后逐阶段执行：`step` 阶段全部成功 → 写 `verifying` → 执行 `verify` 阶段 → 成功写 `succeeded`（`verification_passed=True`、`executed_by=executor:dutyflow`、`execution_finished_at`）；
  5. 任一阶段失败：同阶段剩余 `pending` 步骤标 `skipped`（error「前置步骤失败，未执行」）；若有回滚定义 → 审计 `runbook.rollback_started`，逐条执行回滚；回滚全部成功 → `rolled_back`（`rollback_reason`、`verification_passed=False` 若失败发生在验证阶段）；回滚也失败 → `failed`（`execution_error` 追加「回滚止损也失败：…」）；无回滚定义 → 直接 `failed`；
  6. 成功路径把未触发的回滚步骤标 `skipped`（error「未触发回滚（执行与验证均通过）」）；
  7. 每一步都 `commit` 并写审计/事件；异常时释放锁并把 `executing/verifying` 标 `failed`（`interrupted=True`）；
  8. 执行器重启后 `recover_interrupted_runs` 对遗留 `executing/verifying` 逐个抢锁后标 `failed`（原因「执行器重启，执行中的计划被中断…」），避免僵尸「执行中」。

**事件与审计**（全部在同一事务内与状态更新一起提交；MQ 事件在执行器仍不发送，只落时间线）：

| 阶段 | 审计动作（`AUDIT_ACTION_LABELS`） | 时间线事件（`EVENT_TYPE_LABELS`） |
| --- | --- | --- |
| 执行开始 | `runbook.execution_started`（执行器开始执行） | `runbook_execution_started` |
| 执行成功 | `runbook.execution_succeeded`（执行完成并通过验证） | `runbook_execution_succeeded` |
| 开始回滚 | `runbook.rollback_started`（开始回滚止损） | `runbook_rollback_started` |
| 回滚成功 | `runbook.execution_rolled_back`（已自动回滚止损） | `runbook_rollback_succeeded` + `runbook_execution_rolled_back` |
| 回滚失败 | `runbook.execution_failed`（payload `rollback_failed=true`） | `runbook_rollback_failed` + `runbook_execution_failed` |
| 直接失败/中断 | `runbook.execution_failed`（payload 含 `interrupted`） | `runbook_execution_failed` |

## 5. 动作后端与 RBAC

- `app/executors/k8s.py`：`K8sBackend` 用 in-cluster ServiceAccount + `kubernetes` Python client；`get_rollout` 读 Deployment 的 revision/ready/app_version（含 env `APP_VERSION`、`DEFAULT_LATENCY_MS`）；`rollout_undo` 按目标 revision 选 ReplicaSet 并 patch 回滚模板（`to_revision=previous|正整数`），等 Ready；越界 namespace/deployment 在进入 API 前即被 `ScopeError` 拒绝；
- `app/executors/nginx.py`：`NginxMaintenanceBackend` 读取/更新 ConfigMap `market-entry-conf` 的 `mode`（`normal`/`maintenance`）与 `maintenance.html`（`render_maintenance_page(message)` 生成 503 维护页）；Pod 内 `reloader`（`app/executors/nginx_reloader.py`）每 2s 拉 ConfigMap，写入共享 `emptyDir` 的 `mode.conf`/`maintenance.html`，内容变化时向 nginx master 发 `SIGHUP`；
- `app/executors/httpcheck.py`：仅请求白名单 URL；记录每次尝试的样本（status/duration/ok/error），按 `expect_status`、`max_duration_ms` 判断；超时/连接异常在 `error` 中呈现；
- `app/executors/locks.py`：`RedisLockStore`（生产）/`MemoryLockStore`（测试，`LOCK_BACKEND=memory`）；
- `deploy/k8s/10-rbac.yaml`：SA `dutyflow-executor` + Role（仅 namespace `dutyflow`）：`pods` get/list、`apps/deployments` get/patch、`apps/replicasets` get/list、`configmaps` get/patch **仅 resourceNames `[market-entry-conf]`**、`events` list；**无 secrets / pods-exec / delete / cluster-admin / 跨 namespace**；`market-entry` 另用只读 SA 仅 get 该 ConfigMap；
- `scripts/m4_k8s_prepare.sh` 末尾执行 10 条 `kubectl auth can-i` 自检（含 `get secrets`=no、`delete deployments`=no、`patch configmaps/other-conf`=no、跨 namespace=no），任一 FAIL 退出 1；`smoke_m4.py` 第 9 步再次复核 8 条。

## 6. 验证器与失败自动回滚（故障演练）

**正常路径**：把 `market-query-svc` 从 `v1-good`（0ms）切到坏版本 `v2-bad-<run>`（1500ms）→ 真实告警建单 → `rollback-market-query` 双人审批 → 执行器 `rollout undo` 回 `v1-good` → `/healthz` 200、`/quote` 响应 < 800ms → `succeeded`（`verification_passed=true`）。

**故障演练路径**（验证「验证失败 → 自动回滚止损」）：

1. `kubectl set env` 把 `APP_VERSION` 改为 `v3-bad-<run>`、`DEFAULT_LATENCY_MS=1500`（生成 revision N）；
2. 等 rollout 完成后，再 `set env` 改成 `v4-bad-<run>`、1500ms（生成 revision N+1）——此时 **previous revision 也是坏的**（`v3-bad`）；
3. 让 `v4-bad` 触发 `HighLatency` 告警建单（`release` 标签唯一，保证 groupKey 唯一、新建事故）；
4. 生成 `rollback-market-query` 计划 → 双人审批 → 执行；执行器把 `v4-bad` 回滚到 `v3-bad`（步骤阶段成功），但验证项 `verify /quote max_duration_ms=800` 连续 3 次测得约 1500ms → 验证失败；
5. 引擎自动运行回滚步骤 `r1 nginx.enable_maintenance`（message「行情服务回滚验证中，请稍后重试」）→ `market-entry` 返回 503 维护页 → 计划落 `rolled_back`，`rollback_reason` 记录「响应耗时 1500ms 超过阈值 800ms（共尝试 3 次）」；
6. 随后 `kubectl apply -f deploy/k8s/30-market-query-svc.yaml` 把版本复位为 `v1-good`，再对同一事故生成 `close-maintenance-page` 计划并执行 → 入口恢复 200、`/quote` 快速 → `succeeded`。

该演练能在验收时证明三件事：**执行器真的改了 K8s/Nginx**、**验证失败会自动止损而不是只报错**、**每一步与每次决策都有审计与证据**。

## 7. 告警链路扩展：release 标签与 K8s 抓取

- `demo/market-query-svc/app.py`：`APP_VERSION`（默认 `compose`）作为直方图 `release` 标签；`DEFAULT_LATENCY_MS` 可配（0–5000），`/admin/latency` 仍可运行时改；`/healthz` 返回 `version`；
- `deploy/prometheus/alerts.yml`：`HighLatency` 的表达式聚合 `by (le, release)`，`job=~"market-query-svc|market-query-k8s"`，告警 labels 带 `release: {{ $labels.release }}`；
- `deploy/prometheus/prometheus.yml`：新增 job `market-query-k8s`，目标 `10.0.2.1:30002`（仅本机/内网，注释说明不对外）；
- `deploy/alertmanager/alertmanager.yml`：`group_by: [alertname, service, release]`；
- 为什么必须带 `release`：Alertmanager 以 `group_by` 生成 `groupKey`，而 `alert_ingest` 按 `groupKey` 去重（同一 groupKey 历史上建过事故就合并到旧事故，不再新建）。`release` 唯一化后每次演练/发布产生新 groupKey，从而新建事故；同时 `v4-bad` 回滚到 `v3-bad` 后 `v4-bad` 的告警会 resolved，`alert_resolved` 正确回写。

> 兼容：Compose 里的 `market-query-svc`（:9102）仍保留供 告警链路回归，其 `release=compose`；K8s 内服务 `release` 随 `APP_VERSION` 变化。

## 8. 并发与审计链完整性

**审批/执行请求并发**（`app/services/runbook_workflow.py`）：`_get_run` 使用 `SELECT ... FROM runbook_runs WHERE id=? FOR UPDATE`；MySQL/InnoDB 下同一计划的审批/驳回/执行请求被行锁串行化；SQLite 下由 `app/db.py` 的 `BEGIN IMMEDIATE` 串行化。效果：

- 两个并发 `execute`：一个成功把 `approved → execution_requested`，另一个拿到锁后读到新状态 → `409 approval_required`，审计只多一条 `runbook.execution_requested`；
- 两个审批人并发 `approve`：两票都计入，达到 quorum 后正确进入 `approved`（新增 `test_concurrent_approvals_both_count_toward_quorum`）。

**执行并发**（`app/executors/worker.py`）：Redis 运行锁 + 条件 UPDATE + 单副本 Deployment 三重保证；即使误起两个 worker，同一条执行请求也只会被一个 worker 领取。

**worker 读事务与快照**（2026-12-28 云端复盘）：`run_forever` 全程复用同一个 `Session`。MySQL 默认 `REPEATABLE READ` 下，空闲轮询如果不结束事务，worker 的读视图会冻结在启动瞬间，之后新提交的 `execution_requested` 计划对它永远不可见——现场表现是页面一直「待执行」、`execution_attempts=0`、executor 日志只有启动行、`information_schema.innodb_trx` 有一条从启动时刻一直 `RUNNING` 的事务。修复：`_claim_next` 在空队列/锁后端不可用/候选锁被占用时 `rollback()` 结束读事务，`run_forever`/`run_once` 空轮询再兜底 `rollback()`；`app/db.py` 对非 SQLite 连接统一 `READ COMMITTED`（SQLite 仍由 `BEGIN IMMEDIATE` 串行化）。回归用例见 `tests/test_m4_engine.py` 第 12 节；该问题在 SQLite 本地测试中不会复现（没有 MVCC 快照语义），只能在真实 MySQL 上暴露。

**审计链并发**（`app/audit.py`）：新增 `audit_chain_state` 单行表（`id=1`、`last_hash`、`last_id`、`entries`、`updated_at`）；`append_audit` 在事务内 `SELECT ... FOR UPDATE` 锁状态行 → 取 `last_hash` → 追加新记录 → 更新状态行并 flush；`verify_audit_chain` 除逐条复算外，还核对状态行的 `entries` 与 `last_hash` 是否与记录一致；

- 若状态行缺失但已有审计记录：`_lock_chain_state` 抛 `AuditChainIntegrityError`，拒绝重建链头；`verify` 返回 `valid=false` 并提示「审计链状态行缺失」——防止「删尾 + 删状态行」洗白；
- `sql/004_m4_executor.sql` 建表后对已有库回填状态行（取当前最后一条审计的 hash/id 与总数），历史库迁移后可继续追加；
- 测试：20 线程并发生成审计记录后链完整；删尾、状态行 entries/last_hash 不一致、payload 篡改均可被 `verify` 定位。

## 9. 数据模型与迁移

`sql/004_m4_executor.sql`（MySQL 8.0 / utf8mb4）新增/扩展：

| 对象 | 变更 | 说明 |
| --- | --- | --- |
| `runbook_run_steps`（新表） | `run_id` FK `runbook_runs` CASCADE、`seq`、`phase`（`step`/`verify`/`rollback`）、`step_id`、`title`、`action`、`target`、`params_json`、`status`（`pending`/`running`/`succeeded`/`failed`/`skipped`）、`result_json`、`error`、`started_at`、`finished_at`、`duration_ms`；唯一键 `(run_id, phase, step_id)` | 执行器物化后的逐步骤证据；页面「执行回写」即读此表 |
| `audit_chain_state`（新表） | `id` PK（固定 1）、`last_hash`、`last_id`、`entries`、`updated_at` | 审计链单行状态；并发追加时 `FOR UPDATE` 锁它 |
| `runbook_runs`（扩展） | `execution_started_at`、`execution_finished_at`、`execution_attempts`、`executed_by`、`verification_passed`、`execution_error`、`rollback_reason`、`rolled_back_at` | 执行结果摘要（详情在 `runbook_run_steps`） |
| 数据回填 | `004` 在 `CREATE TABLE` 后 `INSERT ... SELECT` 回填 `audit_chain_state`（取 `audit_logs` 末条 hash/id 与总数，`WHERE NOT EXISTS`） | 老库升级后可继续追加，无需重建链 |

- ORM 对应 `app/models.py` 的 `RunbookRunStep`、`AuditChainState` 与新字段；SQLite 本地由 `scripts/init_db.py` / `Base.metadata.create_all` 建表，`scripts/migrate.py` 对 SQLite 只建缺失表；
- 迁移命令：`docker compose exec app python scripts/migrate.py`（云上 MySQL 会依次应用 `001`–`004`，已应用的跳过）；`--status` 可查看。

## 10. 配置项

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DUTYFLOW_DATA_BIND` | `127.0.0.1` | Compose 中 MySQL/Redis 的宿主机绑定地址；**云上设为 `10.0.2.1`** 供 k3s executor 访问；安全组不放行 3306/6379 |
| `LOCK_BACKEND` | `redis` | 执行器运行锁后端；本地测试/无 Redis 用 `memory`（`tests/conftest.py` 已设） |
| `EXECUTOR_POLL_SECONDS` | `2` | worker 轮询间隔（1–30） |
| `EXECUTOR_LOCK_TTL_SECONDS` | `120` | 运行锁 TTL（30–600），需大于单次执行最坏耗时 |
| `K8S_NAMESPACE` | `dutyflow` | 执行器操作/A 查询的 namespace（白名单固定） |
| `NGINX_NAMESPACE` | `dutyflow` | 维护页 ConfigMap 所在 namespace |
| `NGINX_CONFIGMAP` | `market-entry-conf` | 维护页开关 ConfigMap 名 |
| `K8S_REQUEST_TIMEOUT_SECONDS` | `10` | K8s API 单次请求超时（2–60） |
| `APPROVAL_TTL_SECONDS` | `1800` | 审批窗口与执行窗口（审批与冻结已有） |
| `APPROVAL_QUORUM` | `2` | 四眼审批所需票数（审批与冻结已有） |

注意：`deploy/k8s/40-executor.yaml` 的 executor 环境变量已写死 `LOCK_BACKEND=redis`、`EXECUTOR_POLL_SECONDS=2`、`EXECUTOR_LOCK_TTL_SECONDS=120`、`K8S_NAMESPACE=dutyflow`、`NGINX_NAMESPACE=dutyflow`、`NGINX_CONFIGMAP=market-entry-conf`、`K8S_REQUEST_TIMEOUT_SECONDS=10`；`DATABASE_URL`/`REDIS_URL` 来自 `scripts/m4_k8s_prepare.sh` 运行时生成的 Secret `dutyflow-runtime`（指向 `10.0.2.1`），不入库、不打日志。

## 11. 本地验证（2026-12-25）

- `pytest -q` → **129 passed, 1 warning**（约 11.5s）：首版/登录 15 + 告警与通知 24 + 审批与冻结 12 + 执行器 78（`test_m4_audit.py` 6、`test_m4_executors.py` 60、`test_m4_engine.py` 12）；
- 关键用例：审计 20 线程并发单链/删尾/状态行不一致/payload 篡改；`http.check` 重试与阈值/白名单；K8s fake 的 revision 选择、rollback patch、越界；Nginx render/patch 与 reloader 同步；engine 成功/验证失败自动回滚/回滚也失败/无回滚 failed/步骤失败跳过；worker 并发只成功一次、孤儿回收、`execution_requested` 过期；审批/执行请求并发（`test_concurrent_execute_requests_only_one_wins`、`test_concurrent_approvals_both_count_toward_quorum`）；页面自动刷新 `data-watch-url`、approvals 统计与历史；
- `.preview/check_k8s.py` → 459 项检查（5 个 YAML 文件）全部通过；WSL `bash -n` 通过 4 个脚本；
- 本地界面：`.preview/seed_m4.py` 造出 succeeded / rolled_back / failed / approved-frozen / execution_requested / pending 等状态，`.preview/capture-m4.mjs` 无头 Edge 实测 14 张截图（`docs/evidence/ui/m4-*.png`）：桌面/移动端无横向溢出、执行回写、审批队列统计（待审批 1 / 已通过待执行 1 / 执行队列 1 / 已终结 4）、冻结与人工覆盖、清除按钮不折行；`consoleIssues=[]`、`failedRequests=[]`；
- **本地未跑真实 K8s/Nginx**（本机无 Docker daemon、3 台 Rocky 虚拟机未用于本轮验收；真实执行链路在云上 k3s 验收，见第 12 节与 `docs/evidence/M4-cloud-acceptance.md`）。

## 12. 云端部署与验收

前提：云主机 `47.106.37.90` 已有审批与冻结环境（Compose 9 服务、k3s 待装）；`.env` 含随机 `WEBHOOK_TOKEN`、`ADMIN_*`；演示账号固定（`deploy/demo_users.txt`）；安全组当前放行 22/8080。

### 12.1 更新控制面并切数据面到私网

```bash
cd /opt/dutyflow
mkdir -p /opt/dutyflow-backup
mv docs/evidence/M2-* docs/evidence/M3-* /opt/dutyflow-backup/ 2>/dev/null || true
git fetch https://github.com/2088194197-boop/dutyflow.git main
git merge --ff-only FETCH_HEAD
git log --oneline -1
# .env 追加/更新 DUTYFLOW_DATA_BIND=10.0.2.1
grep -q "^DUTYFLOW_DATA_BIND=" .env && sed -i "s/^DUTYFLOW_DATA_BIND=.*/DUTYFLOW_DATA_BIND=10.0.2.1/" .env || echo "DUTYFLOW_DATA_BIND=10.0.2.1" >> .env
docker compose up -d --build
docker compose restart nginx
docker compose up -d mysql redis
docker compose exec app python scripts/migrate.py
ss -lntp | grep -E "3306|6379"
```

预期：`ss` 显示 `10.0.2.1:3306` 与 `10.0.2.1:6379`（不再是 127.0.0.1）；`migrate.py` 显示 `applying 004_m4_executor.sql … applied`（或已应用）；`curl -sS http://127.0.0.1:8080/readyz` 仍 ok。

> 注意：数据面重新绑定后，`docker compose up -d --build` 里 `app`/`notifier`/`prometheus` 仍通过服务名（compose 内网）访问，不受影响；executor 在 k3s 里走 `10.0.2.1`。

### 12.2 安装 k3s 并放行 30080

```bash
cd /opt/dutyflow
sudo bash scripts/m4_k3s_install.sh --dry-run
sudo bash scripts/m4_k3s_install.sh
kubectl get nodes -o wide
```

- 安装脚本会写入镜像加速、`--disable traefik`、`--tls-san 47.106.37.90` 等（详见 `docs/K3S-INSTALL.md` 第 3–6 节）；
- **阿里云安全组新增入方向规则：TCP 30080，来源 `0.0.0.0/0`**；不要放行 30002 / 3306 / 6379 / 6443；
- 验证安全组：本地浏览器或 `curl -I http://47.106.37.90:30080/`（此时应 502/503，待 12.3 完成变 200）。

### 12.3 准备镜像、RBAC 与工作负载

```bash
cd /opt/dutyflow
sudo bash scripts/m4_k8s_prepare.sh
kubectl -n dutyflow get pods,svc,deploy -o wide
```

预期：`market-query-svc`、`market-entry`、`executor` 三个 Deployment 全部 Ready；10 条 `kubectl auth can-i` 自检全部符合预期；`http://127.0.0.1:30080/` 返回 200 且为行情服务响应；`http://127.0.0.1:30002/healthz` 返回 `version=v1-good`；executor 到 `10.0.2.1:3306/6379` 连通自检通过。

### 12.4 端到端冒烟（`smoke_m4.py`，约 5–8 分钟）

```bash
cd /opt/dutyflow
python3 scripts/smoke_m4.py 2>&1 | tee docs/evidence/M4-smoke.txt
```

脚本以交互方式读取管理员密码（`opsadmin`）；**演示账号密码从 `deploy/demo_users.txt` 读取**；10 步：

1. 健康检查 + 匿名拦截；2. 登录 4 账号 + 预案库 4 项 + 复位 k3s 基线（`kubectl apply -f deploy/k8s`）；3. 管理员写当天 `force_open` 覆盖；4. 设坏版本 `v2-bad-<run>`（1500ms）+ 流量线程 + 等真实告警建单；5. `rollback-market-query` 计划 → 双人审批 → 并发两次 execute（期望 200 + 409）→ 等 `succeeded`；6. 校验步骤（s1/s2/s3/v1/v2 succeeded、r1 skipped）、Deployment 回到 `v1-good/0`、`/quote` < 800ms、页面/审计/事件/告警恢复；7. 故障演练：`v3-bad` → `v4-bad`（previous 也坏）→ 告警建单 → 计划 → 审批 → 执行 → `rolled_back`，断言 `verification_passed=false`、`rollback_reason` 含「响应耗时」「超过阈值 800ms」、入口 503 维护页；8. 复位 `v1-good`，对同一事故执行 `close-maintenance-page` → `succeeded`，入口 200；9. RBAC 8 条 `can-i` 复核；10. 清理覆盖、登出、旧 Cookie 重放被拦、审计链 `valid`。

通过标志：输出 `SMOKE PASSED`（并生成 `docs/evidence/M4-smoke.txt`）。脚本 `finally` 会停流量、清覆盖并重新 apply 清单，失败也会尽量恢复基线。

> 云上装好执行器后**不要再用 `smoke_m3.py` 作验收**：它假定执行请求后仍停留在 `execution_requested`，而常驻 executor 会在数秒内领取并执行，产生竞态。`smoke_m3.py` 定位为本地/无执行器回归（`pytest` 已覆盖状态机）。

### 12.5 浏览器人工验收（建议 6 条）

1. 打开 `http://47.106.37.90:8080`，用 `oncall` 登录；值班台出现「交易时段冻结中」或人工覆盖 chip、待审批队列数量正确；
2. 打开 `http://47.106.37.90:30080/`，应能看到行情入口（正常模式）；
3. 管理员 `opsadmin` 在 `/approvals` 写入当天「不冻结」覆盖（原因如实填写），再清除；确认 chip/人工覆盖列表/审计变化；
4. 打开冒烟生成的事故（`HighLatency`、`release` 含 `v2-bad` 或 `v4-bad`），查看「处置预案」卡片与 `PLANS FOR THIS INCIDENT`；
5. 在「执行回写」面板查看成功/自动回滚计划的逐步结果、验证样本与耗时（执行器冒烟已产生）；打开历史中 `rolled_back` 计划，确认展示「验证失败，已自动回滚止损」、`r1` 成功、入口 503；
6. 移动端宽度（约 390px）检查 `/approvals` 与计划详情无横向溢出。

### 12.6 证据归档与回传

```bash
cd /opt/dutyflow
mkdir -p docs/evidence
docker compose ps > docs/evidence/M4-compose-ps.txt
kubectl -n dutyflow get pods,svc,deploy -o wide > docs/evidence/M4-k8s-resources.txt
kubectl -n dutyflow get deploy market-query-svc -o yaml > docs/evidence/M4-market-query-deploy.yaml
kubectl -n dutyflow logs deploy/executor --tail=120 > docs/evidence/M4-executor.log
kubectl -n dutyflow logs deploy/market-entry -c reloader --tail=80 > docs/evidence/M4-reloader.log
docker compose logs --tail=80 app > docs/evidence/M4-app-log.txt
docker compose logs --tail=80 prometheus > docs/evidence/M4-prometheus.log
docker compose logs --tail=80 alertmanager > docs/evidence/M4-alertmanager.log
curl -sS http://127.0.0.1:8080/healthz | tee docs/evidence/M4-healthz.json; echo
curl -sS http://127.0.0.1:8080/readyz | tee docs/evidence/M4-readyz.json; echo
curl -sS -o docs/evidence/M4-entry-body.html -w "%{http_code}\n" http://127.0.0.1:30080/ | tee docs/evidence/M4-entry-code.txt
kubectl auth can-i --list -n dutyflow --as=system:serviceaccount:dutyflow:dutyflow-executor > docs/evidence/M4-executor-can-i.txt
docker compose exec -T app python scripts/validate_runbooks.py > docs/evidence/M4-runbooks-validate.txt
```

本地回传：

```powershell
scp "root@47.106.37.90:/opt/dutyflow/docs/evidence/M4-*" "D:\dsh\dutyflow\docs\evidence\"
```

截图存 `docs/evidence/ui/cloud-m4/`（命名如 `cloud-m4-console.png`、`cloud-m4-run-succeeded.png`、`cloud-m4-run-rolledback.png`、`cloud-m4-approvals.png`、`cloud-m4-entry-503.png`、`cloud-m4-entry-200.png`）。

### 12.7 回滚与卸载

- 只回退执行面：`kubectl delete -f deploy/k8s`，并把 `.env` 的 `DUTYFLOW_DATA_BIND` 改回 `127.0.0.1` 后 `docker compose up -d mysql redis`（控制面不受影响）；
- 卸载 k3s：`sudo /usr/local/bin/k3s-uninstall.sh`（保留 Compose 与数据卷）；
- 回退代码：`git checkout 931597f`（审批与冻结云验收版本）后重建 app/nginx 并 `docker compose restart nginx`。

## 13. 排障

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| executor 日志 `Connection refused 10.0.2.1:3306` | 数据面仍绑 127.0.0.1，或 `DUTYFLOW_DATA_BIND` 未生效/未重建 | 检查 `.env` 与 `docker compose ps`，`docker compose up -d mysql redis`，`ss -lntp` 确认 `10.0.2.1:3306/6379`；executor 重启 `kubectl -n dutyflow rollout restart deploy/executor` |
| executor Pod `ErrImageNeverPull` / `ImagePullBackOff` | `m4_k8s_prepare.sh` 未成功 import 镜像，或镜像名不匹配 | 重跑 `sudo bash scripts/m4_k8s_prepare.sh`；`kubectl -n dutyflow describe pod -l app=executor` 看事件 |
| 计划停在 `execution_requested` 不动 | executor 未运行/在 CrashLoop/队列过期 | `kubectl -n dutyflow get pods`、`kubectl -n dutyflow logs deploy/executor --tail=80`；`kubectl -n dutyflow rollout restart deploy/executor` |
| 计划一直「待执行」、executor 日志只有启动行、`execution_attempts=0` | 旧版 worker 的 Session 长期不结束事务，MySQL REPEATABLE READ 读视图冻结在启动时刻（2026-12-28 已修复，见第 8 节） | 升级到修复提交，重建并导入 `dutyflow-app:local`（`sudo bash scripts/m4_k8s_prepare.sh` 或手工 `docker build` + `docker save` + `k3s ctr images import`），再 `kubectl -n dutyflow rollout restart deploy/executor`；只 restart 不会加载新代码。修复后过期的空闲计划会被自动标 `expired` |
| 回滚失败：`K8s api_error: 回滚 Deployment dutyflow/market-query-svc 失败：500 Internal Server Error`（smoke 里表现为 `回滚计划未成功：rolled_back`） | 旧版 `_to_dict` 先调用 K8s 模型的 `to_dict()`，得到 snake_case + null 字段（如 `container_port`、`readiness_probe`）的 patch body；`patch_namespaced_deployment` 对普通 dict 不会转 camelCase，API server 做战略合并时报 unknown field 并返回 500（2026-12-28 已修复） | 升级到修复提交后重建 `dutyflow-app:local` 并重新导入（`sudo bash scripts/m4_k8s_prepare.sh`），再 `kubectl -n dutyflow rollout restart deploy/executor`；修复后 `_to_dict` 改用 `ApiClient().sanitize_for_serialization`（camelCase、忽略 None），且 `_api_error`/nginx patch 报错会带出 API server 的 `Status.message`，可直接看到拒绝原因 |
| 计划变 `failed` 且 `execution_error` 含「执行器重启，执行中的计划被中断」 | executor 重启时计划处于 executing/verifying | 确认现场后重新生成计划并重走审批；不要直接改 DB 状态 |
| `rollout_undo` 报「没有可回退的历史版本」 | `market-query-svc` 只有 1 个 revision（从未 `set env` 或 apply 过第二版） | 先 `kubectl -n dutyflow set env deploy/market-query-svc APP_VERSION=v2-bad-<run> DEFAULT_LATENCY_MS=1500` 生成新 revision，再演练 |
| 验证 `/quote` 一直超时但服务正常 | `DEFAULT_LATENCY_MS` 仍为 1500，或流量未打到新版本 | `kubectl -n dutyflow get deploy market-query-svc -o yaml | grep -A2 -E "APP_VERSION|DEFAULT_LATENCY_MS"`；`kubectl -n dutyflow rollout status deploy/market-query-svc` |
| `http://47.106.37.90:30080` 不通 | 安全组未放行 30080，或 `market-entry` 未就绪 | 安全组放行 TCP 30080；`kubectl -n dutyflow get svc market-entry`、`kubectl -n dutyflow get pods -l app=market-entry` |
| 维护页不生效（入口仍 200） | `mode` 未 patch 或 reloader 未 SIGHUP | `kubectl -n dutyflow get cm market-entry-conf -o jsonpath="{.data.mode}"` 应为 `maintenance`；`kubectl -n dutyflow logs deploy/market-entry -c reloader --tail=50`；2s 内应生效 |
| 故障演练没有新建事故 | 告警 groupKey 与历史事故相同（`release` 未变）或未产生 `/quote` 流量 | 每次用新的 `APP_VERSION`（`v2-bad-<run>`/`v4-bad-<run>`）；确认 `smoke_m4.py` 的流量线程与 Prometheus target `market-query-k8s` 为 up |
| 云上 `smoke_m3.py` 在 execute 步骤失败 | 常驻 executor 已把计划推进到 executing/succeeded | 属预期；云上执行器验收用 `smoke_m4.py`；本地/无 executor 环境才跑 `smoke_m3.py` |
| 8080 返回 502 | app 重建后 nginx 未重启/上游 IP 变化 | `docker compose restart nginx` |
| 迁移报 `Duplicate column`/`Table already exists` | 手工改过库或 004 部分执行 | `docker compose exec app python scripts/migrate.py --status` 核对 `schema_migrations`；必要时手工补 `schema_migrations` 记录后再跑 |

## 14. 已知限制

1. **单节点 k3s + 单副本 executor**：无高可用；executor 重启期间执行中的计划会被标 `failed`（不会自动重试）；
2. 数据面（MySQL/Redis/RabbitMQ）仍在 Compose，非 K8s 内 StatefulSet；`10.0.2.1` 仅私网可达，安全组不放行；
3. 无 NetworkPolicy；RBAC 只约束 K8s API，不限制 executor 对 `10.0.2.1` 的网络访问；
4. 动作白名单固定为 `market-query-svc` + `market-entry-conf`；`http.check` 仅允许四个内部前缀；不是通用运维执行平台；
5. `rollout_undo` 只支持 `previous` 或显式 revision；不支持任意版本回滚/蓝绿；
6. 验证只支持 `http.check`（状态码 + 耗时）；没有更丰富的指标断言（如直接查 Prometheus）；
7. 执行器尚无 Prometheus 指标（队列深度/执行耗时/失败率），仅日志 + DB 可观测；
8. 维护页配置由 reloader 每 2s 轮询 ConfigMap，非事件驱动，切换有最多约 2s 延迟；
9. k3s 版本固定为 `v1.37.4+k3s1`；升级需手工替换镜像/脚本；
10. 故障演练后需按第 12 节复位 `v1-good` 与关闭维护页；`smoke_m4.py` 会自动复位，但人工演练后要手动执行；
11. 既有安全遗留：HTTP 明文（`COOKIE_SECURE=false`）、无登录限速、无 CSRF token、/docs 公开；安全组 SSH 来源限制/RDP 清理待用户确认；
12. 本地 3 台 Rocky 的 kubeadm 集群未用于执行器验收（云上单节点 k3s 即满足演示与作品要求）；
13. 云主机 4C8G 上同时跑 Compose 9 服务 + k3s 三工作负载，内存偏紧：Prometheus 保留 3 天、Grafana/Loki 未部署；
14. 演示账号固定密码（`deploy/demo_users.txt`）仅用于演示；生产应改为个人账号 + 强口令 + 定期轮换。

## 15. 文件清单

| 类别 | 文件 |
| --- | --- |
| 执行器 | `app/executors/__init__.py`、`k8s.py`、`nginx.py`、`nginx_reloader.py`、`httpcheck.py`、`engine.py`、`worker.py`、`locks.py` |
| 后端 | `app/audit.py`、`app/models.py`、`app/config.py`、`app/db.py`、`app/runbooks.py`、`app/services/runbook_workflow.py`、`app/main.py`、`app/api/runbooks.py` |
| 前端 | `templates/runbook_run.html`、`templates/approvals.html`、`templates/incident.html`、`templates/console_base.html`、`templates/base.html`、`app/static/app.css`、`app/static/app.js` |
| 演示/观测 | `demo/market-query-svc/app.py`、`deploy/prometheus/prometheus.yml`、`deploy/prometheus/alerts.yml`、`deploy/alertmanager/alertmanager.yml` |
| K8s | `deploy/k8s/00-namespace.yaml`、`10-rbac.yaml`、`20-market-entry.yaml`、`30-market-query-svc.yaml`、`40-executor.yaml` |
| 预案 | `runbooks/inspect-market-query.yaml`、`open-maintenance-page.yaml`、`rollback-market-query.yaml`、`close-maintenance-page.yaml` |
| 迁移/脚本 | `sql/004_m4_executor.sql`、`scripts/m4_k3s_install.sh`、`scripts/m4_k8s_prepare.sh`、`scripts/smoke_m4.py`、`scripts/validate_runbooks.py` |
| 测试 | `tests/test_m4_audit.py`、`tests/test_m4_executors.py`、`tests/test_m4_engine.py`（另 `tests/conftest.py`、`tests/test_m2*.py`、`tests/test_m3.py` 有同步调整） |
| 文档/证据 | `docs/EXECUTOR.md`、`docs/K3S-INSTALL.md`、`docs/evidence/ui/m4-*.png`、`docs/evidence/M4-*`（验收后）、`docs/evidence/M4-cloud-acceptance.md`（验收后） |
| 配置 | `.env.example`（执行器段）、`docker-compose.yml`（`DUTYFLOW_DATA_BIND`）、`requirements.txt`（kubernetes）、`Dockerfile`、`.gitignore` |

## 16. 关联文档

- [审批与冻结：Runbook DSL、四眼审批与交易时段冻结](RUNBOOK-APPROVAL.md)：DSL、四眼审批、交易时段冻结、break-glass；
- [k3s 部署与运维手册](K3S-INSTALL.md)：安装、镜像导入、Secret、RBAC 自检、排障、卸载；
- [告警与通知：告警与值班状态机](ALERT-ACTION.md)：Prometheus/Alertmanager、ack/resolve、通知；
- [README](../README.md)：执行器状态、回放与复盘、运维收尾；
- [TECH-STACK](TECH-STACK.md)：技术栈全景与读码顺序。
