# M4 上云故障复盘（2026-12-28）

> 背景：把 M4（`5a58a30`，本地已完成）从 `931597f`（M3）升级到阿里云 ECS，装 k3s 执行面，跑通 `smoke_m4.py` 并完成公网 UI 验收。
> 范围：2026-12-28 当天 09:50–15:30 CST 云上部署与验收全过程；只记录“卡住过、报过错、或差点造成误判”的问题。
> 一句话结论：**当天 11 个卡点全部清掉，其中 2 个是真正的产品缺陷（执行器读视图、K8s 序列化），其余是脚本健壮性、接口契约、网络与操作问题；最终 `prepare` 16/16、`smoke_m4` 10/10、审计链 `valid=true entries=239`，修复落在 6 个 fix 提交 + 1 个文案提交。**

## 0. 一页看懂

| 类别 | 数量 | 编号 | 是否产品缺陷 | 是否已修复/规避 |
| --- | --- | --- | --- | --- |
| 产品代码（执行器读出、K8s 写回） | 2 | E4、E5 | 是 | 已修（35fde73、57e69f8） |
| 脚本健壮性 / 接口契约 | 3 | E1、E2、E3 | 否（脚本/契约缺陷） | 已修（f8833cc、3846d75、183d979） |
| 网络与操作 | 2 | E6、E7 | 否 | 已规避（HTTP/1.1 + bundle；重试） |
| 排障命令误用 | 1 | E8 | 否 | 无需修（换命令） |
| 验收采集工具 | 1 | E9 | 否（浏览器缓存） | 已重截并修正报告 |
| 展示文案过期 | 1 | E10 | 否 | 已修（61adc18），云上待重建 |
| 操作约定（证据与 git 工作树） | 1 | E11 | 否 | 已按约定规避 |

最值得记住的三件事：

1. **E4（执行器读视图）**：常驻 worker 复用 Session + MySQL `REPEATABLE READ` + 空闲不结束事务 → 读视图冻结在启动瞬间，之后新提交的执行请求永远看不见。本地 SQLite 测试全绿也发现不了。
2. **E5（K8s 序列化）**：K8s Python 模型的 `.to_dict()` 是 snake_case + null，不是 API server 要的 wire format；用它做 strategic-merge-patch 被 500 拒绝，且旧错误处理把服务端真实原因丢掉了。
3. **E1/E6 是环境陷阱**：`sudo` 的 `secure_path` 不含 `/usr/local/bin`（k3s/kubectl 在那）；云上 `git fetch` 会假成功（`Already up to date.` 但 HEAD 没动）。

当天最终结果：

- `m4_k8s_prepare.sh`：`PASS=16 FAIL=0`（k3s v1.37.4+k3s1 Ready；3 个 Pod Running；NodePort 30080/30002；RBAC 10 项全过）；
- `smoke_m4.py`：`run=20261228070430`，10/10 `M4 SMOKE PASSED`（真实回滚 `RB-20261228-F70360` succeeded，rev 14→15；故障演练 `RB-20261228-77ECB9` 验证失败自动回滚 1503ms>800ms + 维护页 503；恢复 `RB-20261228-35507C` succeeded；审计 entries=203）；
- 验收后复核（15:29 CST）：审计链 `valid=true entries=239`；公网 8080 匿名 `/`→303、`/api/v1/incidents`→401；30080 正常返回 v1-good JSON；30002/3306/6379/6443 公网探测均为 `000`（不可达）；
- 云端 UI 重放 20 张截图（`docs/evidence/ui/cloud-m4/`，含 503 维护页与恢复 200），无 JS 异常、无失败请求；正式记录见 [docs/evidence/M4-cloud-acceptance.md](evidence/M4-cloud-acceptance.md)。

## 1. 错误总表

| 编号 | 时间（CST，约） | 现象（你看到的/命令输出） | 归类 | 根因（一句话） | 处置 / 提交 |
| --- | --- | --- | --- | --- | --- |
| E1 | 10:00–10:11 | 安装脚本末尾 `kubectl: command not found`；接着 prepare 报「未找到 k3s」，但 k3s 实际已启动 | 环境 + 脚本 | Rocky `sudo` 的 `secure_path` 不含 `/usr/local/bin`，k3s/kubectl 在那里；脚本与 smoke 都假设 PATH 正确 | f8833cc：三个脚本显式补 PATH + 兜底软链，smoke 子进程补 PATH |
| E2 | 13:5x–14:11 | prepare `自检汇总: PASS=15 FAIL=1`；人工复核一切正常，重跑 `PASS=16 FAIL=0` | 脚本健壮性 | 自检把「rollout 刚结束 NodePort 未同步」的瞬时 000/503 当失败；`can-i` 输出带 Warning 前缀行，按整串比对 `yes/no` 失败 | 3846d75：HTTP 探针重试 5×2s；can-i 统一取最后一行 |
| E3 | 10:1x–10:19 | smoke step 5 返回 422：`body.runbook_name` `Field required` | 接口契约 | 路径已带 `runbook_name`，API 却仍要求 body 必填；smoke 发 `{}` 成为第一个「只给路径」的消费者 | 183d979：删除 `PlanRequest`，body 可空；+1 测试 |
| E4 | 10:2x–11:15 | 审批+请求执行后页面一直「待执行」，worker 只有启动日志；run `#7` 超时变 `expired`；`innodb_trx` 有自启动起未结束的 RUNNING 事务 | **产品缺陷** | 常驻 worker 复用 Session + MySQL REPEATABLE READ + 空闲轮询不结束事务 → 读视图冻结，新 `execution_requested` 永远不可见 | 35fde73：空转分支 `rollback()` + 非 SQLite 连接 `READ COMMITTED`；+6 测试 |
| E5 | 14:4x | prepare 16/16 后 smoke step 5：`rolled_back（K8s api_error: 回滚 Deployment dutyflow/market-query-svc 失败：500 Internal Server Error）` | **产品缺陷** | `_to_dict()` 用模型 `.to_dict()` 产出 snake_case+null（`container_port`/`readiness_probe`），被 strategic-merge-patch 当 unknown field 拒绝；旧 `_api_error` 丢掉服务端 message | 57e69f8：`ApiClient().sanitize_for_serialization` + `api_error_detail()` 拼接详情；+5 测试；109ac6b 补文档 |
| E6 | 10:0x–10:1x、14:5x | `git fetch` 报 `HTTP/2 stream ... not closed cleanly`、`curl 28 ... timed out`、`expected flush after ref listing`，但随后 `Already up to date.`，HEAD 没动 | 网络 + 操作 | 云上到 GitHub 链路不稳；fetch 失败后 `FETCH_HEAD` 仍是旧值，`Already up to date.` 制造「已同步」假象 | `git -c http.version=HTTP/1.1 fetch` + `git log -1` 校验；仍失败改本地增量 bundle；合并前校验 HEAD |
| E7 | 重建 app/nginx 后 | `curl: (56) Recv failure: Connection reset by peer`，HTTP 状态 `000` | 瞬态（环境） | 重建瞬间 nginx 正在重启/upstream 未就绪；连接被重置 | 等 healthy + `docker compose restart nginx` 后重试；无代码改动 |
| E8 | 排查 E4 时 | `kubectl logs ... --previous` 报 `BadRequest: previous terminated container "executor" ... not found` | 排障命令误用 | 该 Pod 从未重启，不存在「上一次容器」；`--previous` 只适用于重启过的容器 | 去掉 `--previous` 看当前日志；先 `kubectl get pods` 看 RESTARTS |
| E9 | 15:2x | 19 号截图与 16 号维护页字节完全相同（166502）；报告 `entryPage` 仍是旧 503，但 curl 已是 200 JSON | 验收采集工具 | 同一浏览器会话导航回同一 URL，Edge 复用缓存/bfcache 旧页；30080 无 `Cache-Control`；采集脚本未校验内容 | 新 profile + 缓存穿透查询串重截（10763 字节）；更新报告并留档旧值 |
| E10 | 15:2x | 云端登录页/事故页/预案库文案仍是 M3（页脚、徽标、proof 4 行、note-foot） | 展示文案 | M4 改了功能与文档，但展示层版本文案未同步；云端仍是 109ac6b | 61adc18：登录页 5 行 proof 链 + M4 页脚 + 事故/预案库 note-foot；本地 141 passed；云上待重建 |
| E11 | 14:5x | 风险项：云上 `docs/evidence/M4-*` 是未跟踪文件，若不挪走，`git merge --ff-only` 会因同名文件被覆盖而中止 | 操作约定 | 验收产物直接落在仓库工作树；先前 M1.5 验收已撞过 `untracked working tree files would be overwritten` | merge 前 `mv docs/evidence/M4-* /opt/dutyflow-backup/`，合并后重新生成；DB 先 mysqldump 备份 |

## 2. 逐条复盘

### E1｜k3s 装好了，脚本却找不到 `kubectl` / `k3s`

**现象**

```text
scripts/m4_k3s_install.sh: line 458: kubectl: command not found
[m4_k8s_prepare][ERROR] 未找到 k3s：请先执行 sudo bash scripts/m4_k3s_install.sh
```

此时 k3s 服务其实已经起来（journal 已出现 `Caches are synced`），所以「未找到 k3s」是误导性报错。

**定位**：`ls /usr/local/bin` 里有 `k3s`、`kubectl`、`crictl`；但 `sudo bash -c 'command -v kubectl'` 为空。Rocky/RHEL 的 `sudo` 会用 `secure_path` 覆盖 PATH（默认 `/usr/sbin:/usr/bin:/sbin:/bin`，不含 `/usr/local/bin`）；而 k3s 官方安装器把二进制放在 `/usr/local/bin`。安装脚本在 `set -euo pipefail` 下跑到 `kubectl get nodes` 失败退出，后面的 kubeconfig 软链等收尾步骤没有执行，prepare 的预检因此连锁失败。

**修复**（`f8833cc`，10:11）：

- `scripts/m4_k3s_install.sh`、`scripts/m4_k8s_prepare.sh` 顶部显式 `export PATH="/usr/local/bin:/usr/local/sbin:${PATH:-...}"`；
- installer 在 `ensure_k3s_running` 后兜底 `ln -sf /usr/local/bin/k3s /usr/local/bin/kubectl`；prepare 预检缺 `kubectl` 时自动补链，并把报错文案改成能区分「没装」与「PATH 没找到」；
- `scripts/smoke_m4.py` 的 `kubectl()` 子进程 env 补 `/usr/local/bin`；`shutil.which("kubectl")` 失败时回退 `/usr/local/bin/kubectl`。

**验证**：重跑 `sudo bash scripts/m4_k8s_prepare.sh` 通过；`export PATH=/usr/local/bin:$PATH; python3 scripts/smoke_m4.py` 能正常调 kubectl。

**教训**：`sudo bash script.sh` 不能继承你的 PATH；脚本自己补 PATH + 用 `command -v` 显式检查 + 报错写清「检查了什么路径」。

### E2｜prepare 自检 `PASS=15 FAIL=1`，但服务其实正常

**现象**：`[m4_k8s_prepare] 自检汇总: PASS=15 FAIL=1`；人工复核 30080 入口、`/healthz`、RBAC 10 条、数据面都绿；重跑 `PASS=16 FAIL=0`。

**定位**：FAIL 不是固定某项；两类原因——

1. `rollout` 刚结束，NodePort/Endpoints 尚未同步，`curl` 探针拿到瞬时的 `000`/`503`，自检只探一次就判失败；
2. `kubectl auth can-i` 的 stdout 若带 Warning 等前缀行，`out` 变成多行，与 `yes`/`no` 比较失败。

**修复**（`3846d75`，14:11）：`check_http_entry` / `check_http_health` 各重试 5 次、间隔 2s，命中 200 即过；`check_rbac` 的 10 条 can-i 全部加 `| tr -d '\r' | tail -n 1`。

**验证**：重跑 `sudo bash scripts/m4_k8s_prepare.sh 2>&1 | tee docs/evidence/M4-prepare.txt` → `PASS=16 FAIL=0`（归档在 `docs/evidence/M4-prepare.txt`）。

**教训**：验收脚本要区分「暂时没就绪」和「配置真错」；重试要有上限；解析外部命令输出要防 Warning 噪声，取最后一行。

### E3｜smoke 422：路径里已有 runbook 名，body 却还要求必填

**现象**

```text
[FAIL] POST /api/v1/incidents/9/runbooks/rollback-market-query/plan 期望 HTTP (201,)，实际 422:
{"detail":[{"type":"missing","loc":["body","runbook_name"],"msg":"Field required","input":{}}]}
```

**定位/根因**：`app/api/runbooks.py` 里残留 `PlanRequest`（Pydantic，`runbook_name` 必填、`extra="forbid"`）。API 设计上资源名已经在路径 `/runbooks/{runbook_name}/plan`，body 再要求同名字段属于重复约束；M3 的调用方在 body 里带了 `runbook_name`，所以旧调用一直没暴露；M4 的 `smoke_m4.py` 发 `{}`，成为第一个「只给路径」的消费者。

**修复**（`183d979`，10:19）：删除 `PlanRequest`，`create_plan` 不再接收 body（路径参数即权威）；`tests/test_m3.py` 新增 1 个测试，确认 `{}` 可生成计划。

**教训**：同一信息只保留一个权威来源；接口改动的验收要包含「真实消费者」（smoke 脚本就是契约测试）；`extra="forbid"` + 必填字段在演进时要格外小心。

### E4｜审批通过了、执行请求也在，worker 却永远「看不见」它（当天最隐蔽）

**现象**

- 审批 2/2 通过，值班员点「请求执行」后，计划页一直显示「待执行 / 执行器处理中 · 自动刷新」，3 秒自动刷新也不变；
- `kubectl -n dutyflow logs deploy/executor` 只有启动行：`executor worker starting: poll=2.0s lock_backend=redis`，没有报错；
- smoke 最终报 `[FAIL] 等待超时（240s）：计划 #7 进入终态`；run `#7 RB-20261228-6A8A23` 在 30 分钟执行窗口后变成 `expired`（历史列表显示「已过期 / 执行窗口超时」）；
- 排查时 worker 进程在 `processlist` 里是 `Sleep`（一条已空闲 1677s），而 `information_schema.innodb_trx` 有一条自 worker 启动（02:14:25）起一直 `RUNNING` 的事务（`trx_id` 700、`trx_mysql_thread_id` 700、`trx_query=NULL`）。

**定位/根因**：executor worker 是常驻进程，复用同一个 SQLAlchemy `Session` 轮询。MySQL 默认隔离级别 `REPEATABLE READ`：一次普通 `SELECT` 会开启一致性读快照，Session 不 commit/rollback 事务就不结束；之后 worker 每轮 SELECT 都复用启动瞬间的读视图——**worker 启动之后才插入的 `execution_requested` 行，对它永远不可见**。页面侧一切正常（审批、审计、时间线都写进去了），只有 worker 看不到任务，所以日志「安静」。

为什么本地没发现：本地与 CI 用 SQLite（没有 MySQL 的 REPEATABLE READ 读视图行为）；执行器单测是短会话、按次新建/关闭；`129 passed` 的测试集没有覆盖「长驻 worker 先启动 → 之后才插入任务 → 下一轮轮询能否看见」这个真实时序。

**修复**（`35fde73`，11:15）：

- `app/executors/worker.py::_claim_next`：所有「空手而归」的路径（无候选、锁不可用、候选全被占）以及正常返回前都 `db.rollback()`；`run_once` 在 `process_once` 返回 `None`（空队列）时也 `db.rollback()`；
- `app/db.py`：新增 `_isolation_level_for(database_url)`，非 SQLite 连接统一 `READ COMMITTED`（SQLite 保持默认，避免影响本地 `BEGIN IMMEDIATE` 串行化）；
- `tests/test_m4_engine.py` 新增 6 个回归测试（空队列/锁不可用/候选被占/run_once 空转/run_forever 每轮 rollback/MySQL 隔离级别为 READ COMMITTED）；`docs/M4-EXECUTOR.md` 补排障说明。

**验证**：重建并导入执行器镜像、rollout 后，新 worker 日志出现 `expired 1 stale execution request(s)`（过期清理生效）；重跑 smoke，run `#9 RB-20261228-F70360` 在 6 秒内走完 `executing → verifying → succeeded`（07:05:09 claimed → 07:05:15 succeeded）。

**教训**

- 常驻消费者/轮询进程：**每轮空转也要结束事务**；不要假设「只读 SELECT 不开事务」；长生命周期 Session 的隔离级别要显式；
- 本地 SQLite 与云上 MySQL 的隔离级别/MVCC 差异属于上云验证项；这类 bug 只能靠「真实 MySQL + 真实 worker 进程 + 先启动后插入」的时序覆盖（本地可用 MySQL 容器或专门的集成用例）；
- 排障时「服务活着、日志安静、任务不动」→ 先查 `innodb_trx` / `processlist` 长事务与锁，再查 worker 的读视图；别只盯应用日志；
- 可选的下一步加固（本次未做，列入 M5/M6 观察项）：给执行队列加滞后指标（最老 `execution_requested` 等待时长）与告警，worker 心跳上报。

### E5｜回滚它自己 500：`.to_dict()` 不是 K8s API 的 wire format

**现象**

```text
[FAIL] 回滚计划未成功：rolled_back（K8s api_error: 回滚 Deployment dutyflow/market-query-svc 失败：500 Internal Server Error）
```

这条出现在 prepare `PASS=16 FAIL=0` 之后的第一轮 smoke（step 5），run 最终停在 `rolled_back`，失败原因就是上面这条裸 500。

**定位/根因**

- 执行器的实现是「验证失败 → 调 `rollout_undo` 把 Deployment 回滚到 `to_revision`」；`rollout_undo` 通过 strategic-merge-patch Deployment 的 pod template 实现；
- `app/executors/k8s.py::_to_dict()` 用 K8s Python 模型自带的 `.to_dict()` 把 `ReplicaSet`/`PodTemplateSpec` 转 dict，产出的是 **snake_case + null 字段**（`container_port`、`readiness_probe`、`creation_timestamp` 等）；API server 收到 patch 把其中字段当 unknown field 拒绝，返回 500；
- 旧的 `_api_error()` 只取 `exc.status`/`exc.reason`（裸 `500 Internal Server Error`），API server 真正的 `Status.message` 在 `exc.body` 里被丢掉——所以日志里看不出原因；
- 本地单测用 Fake 对象 + 手写 dict，只断言了 patch 内容的结构，没有真实 K8s 模型的 wire format；本地也没有真实 API server，**这个 500 只在真实集群的「故障演练触发回滚」时才会出现**。

**修复**（`57e69f8`，14:46）：

- `k8s.py::_to_dict` 优先 `ApiClient().sanitize_for_serialization(value)`（camelCase、忽略 None），异常才回退 `to_dict()`；
- `base.py` 新增 `api_error_detail(exc)`：解析 `ApiException.body`（JSON 的 `message`/`reason`，截断到 500 字符），`k8s.py::_api_error` 与 `nginx.py::_patch` 拼接详情；
- 新增 5 个真实模型/错误详情回归测试（`tests/test_m4_executors.py` +188 行）：真实 `ReplicaSet` 模型序列化为 camelCase 且无 null；真实模型 rollout undo patch 断言 camelCase；API server `Status.message` 带出；RBAC hint 保留并追加详情；Nginx patch 错误带详情；
- `docs/M4-EXECUTOR.md` §13 记录；`109ac6b`（14:47）在 `docs/M4-K3S-INSTALL.md` 记录 rollout-undo 500 根因与升级步骤。

**验证**：用本地增量 bundle 同步后重建/导入镜像、重跑 smoke（`run=20261228070430`）：

- step 5 真实事故回滚 `RB-20261228-F70360`：`succeeded`，rev 14 → 15（`v2-bad-…` → `v1-good`）；
- step 7 故障演练 `RB-20261228-77ECB9`：`rolled_back` —— 这次是**预期内**的自动回滚：验证失败（`响应耗时 1503ms 超过阈值 800ms（共尝试 3 次）`）+ 维护页 503 生效；
- 最终 10/10 `M4 SMOKE PASSED`。

**教训**

- 与外部 API 的边界用官方序列化（`sanitize_for_serialization`），不要把模型 `.to_dict()` 直接当请求体；
- 错误处理必须带服务端 message：`ApiException.body` 才有真正原因；错误信息是排障契约的一部分，不要只留状态码；
- 单测至少覆盖「真实模型 → wire format」；有真实集群/真实服务端时，回滚路径必须真跑（本次就是故障演练才发现回滚本身坏了）；
- 回滚是「安全网」，安全网本身的故障概率要在演练里验证，而不是假设它不会坏。

### E6｜云上 `git fetch` 假成功：`Already up to date.` 但 HEAD 没动

**现象**

```text
fatal: unable to access 'https://github.com/2088194197-boop/dutyflow.git/': HTTP/2 stream 1 was not closed cleanly before end of the underlying stream
error: RPC failed; curl 28 Failed to connect to github.com port 443: Connection timed out
fatal: expected flush after ref listing
Already up to date.
```

随后 `git log -1` 仍是旧 HEAD（`3846d75`）。

**根因**：云上到 GitHub 的链路不稳定（HTTP/2 断流、443 超时）；更危险的是 fetch 失败后 `FETCH_HEAD` 仍是旧值，`merge --ff-only FETCH_HEAD` 报 `Already up to date.`，看起来「合并成功」，实际没有拿到新提交。

**处置**：

1. 改用 `git -c http.version=HTTP/1.1 fetch https://github.com/2088194197-boop/dutyflow.git main`，之后**必须** `git log -1` 校验 HEAD（成功时输出 `Updating f8833cc..183d979` / `Fast-forward`）；
2. 仍超时就走本地增量 bundle：`git bundle create D:\dsh\dutyflow-m4fix.bundle main "^3846d75"`（5,985 字节，只含增量）→ `scp` 到 `/opt/` → 云上 `git fetch /opt/dutyflow-m4fix.bundle main:refs/remotes/bundle/main && git merge --ff-only bundle/main`；
3. merge 前先 `mv docs/evidence/M4-* /opt/dutyflow-backup/ 2>/dev/null || true`（见 E11）；每次 merge 后 `git log -1` 与 `git status --short` 双确认。

**验证**：bundle 合并后 `git log -1` = `109ac6b`；随后重建 → prepare → smoke 通过。

**教训**：云上同步失败后不要直接 rebuild/验收；`fetch && merge` 要在每步后校验 HEAD；把「HTTP/1.1、bundle 兜底、HEAD 校验」写进升级手册；git 的「成功文案」不等于拿到了新提交。

### E7｜重建瞬间的 `curl: (56) Connection reset by peer`

**现象**：`docker compose up -d --build` 完成后立即 `curl 127.0.0.1:8080/readyz` → `curl: (56) Recv failure: Connection reset by peer`，状态码 `000`。

**根因**：app/nginx 重建时 nginx 正在重启或 upstream 尚未就绪，连接被重置；属于瞬态。另：app 容器重建后 nginx 会缓存旧 upstream IP，必须 `docker compose restart nginx`（M1 起的既有教训）。

**处置**：等 `docker compose ps` 显示 healthy，`docker compose restart nginx` 后再 curl / 跑 smoke；无代码改动。

**教训**：`000`/连接重置先看容器状态与 nginx 重启，不要改代码；把「重建后 restart nginx + 等 healthy」固化为升级步骤。

### E8｜`kubectl logs --previous` 的 BadRequest

**现象**：`kubectl -n dutyflow logs deploy/executor --previous --tail=40` 报 `Error from server (BadRequest): previous terminated container "executor" in pod "executor-66d8477b5b-gfcrr" not found`。

**根因**：该 Pod 的容器从未重启，不存在「上一次容器」；`--previous` 只适用于 CrashLoop/重启后的旧容器日志。

**处置**：去掉 `--previous` 看当前日志（`kubectl -n dutyflow logs deploy/executor --tail=80`）；先 `kubectl get pods` 看 `RESTARTS` 列，只有 >0 才用 `--previous`；需要事件看 `kubectl describe pod`。

**教训**：排障命令的适用前提要先确认，kubectl 的 BadRequest 不是应用错误。

### E9｜恢复后的 30080 截图还是旧 503（bfcache）

**现象**：`cloud-m4-19-entry-restored-200.png` 与 16 号维护页截图字节完全相同（166502），`capture-report.json` 的 `checks.entryPage` 也还是旧 503 维护页文本；但直接 `curl` 30080 已是 200 JSON。

**根因**：采集脚本在同一浏览器会话里先访问过 30080 维护页（503），`close-maintenance` 恢复后再导航回同一 URL 时，Edge 复用了缓存/bfcache 的旧页面；30080 的响应没有 `Cache-Control` 头；采集脚本只按 URL 取页面，没有校验内容/字节。

**处置**：`.preview/recapture-entry.mjs` 用全新 Edge profile + `?from=cloud-m4-restored` 缓存穿透重截 → 19 号截图更新为 10763 字节的 v1-good JSON 页；`.preview/update_capture_report.py` 更新 `shots[18].bytes`，把 `checks.entryPage` 改为重截结果，并把旧值留档为 `checks.entryPageOriginalStaleCache` + `notes`。

**教训**：截图验收要断言内容/字节（截图与报告交叉校验），不能只看文件名；浏览器验收「状态切换/恢复」时用新会话或缓存穿透；非控制台入口（30080 裸 JSON/503）没有缓存头是演示形态，可接受，但别把旧页当证据。

### E10｜功能是 M4，文案还是 M3

**现象**：审阅云端截图时发现登录页左下角徽标 `M3`、页脚 `DutyFlow M3 · 四眼审批与冻结窗口`、proof 链只有 4 行（ALERT/INCIDENT/EVIDENCE/RUNBOOK）；事故详情与预案库的 `note-foot` 也写 M3。

**根因**：M4 主要改功能与文档，展示层的版本标识/说明性文案没同步；云端仍是 `109ac6b`（文案修复前）。

**修复**（`61adc18`，15:28）：

- 登录页：lede 加「执行」；proof 链改为 5 行 `ALERT 01 去重·建档 / INCIDENT 02 定级·时间线 / RUNBOOK 03 四眼审批·冻结窗口 / EXECUTION 04 K8s·Nginx·自动回滚 / EVIDENCE 05 审计·可验证`；左下角 tag → `M4`；副标题「输入控制台账号，继续处理事故、审批放行并跟踪执行回滚。」；安全说明补「请求执行与执行回滚」；页脚「DutyFlow M4 · 执行器与验证回滚」；
- 事故详情、预案库 `note-foot` 更新为 M4 并补执行器事件/`executor:dutyflow` 表述。

**验证**：本地 `141 passed`；`.preview/check-login.mjs` 检查 `proofRows=5`、1440×1000 与 390×844 均无横向溢出；已 push（`origin/main=61adc18`）。

**遗留**：云上尚未重建 app（仍 `109ac6b`），登录页仍是旧文案；`docker compose up -d --build app && docker compose restart nginx` 后重截 01 号图（见 M4 验收文档「遗留」）。

**教训**：版本号、页脚、note-foot 也是验收面；每个里程碑收尾做一次「M 文案 grep + 登录页/空状态检查」；把展示层文案纳入 release checklist。

### E11｜未跟踪的验收证据会挡住 `git merge --ff-only`（本次已规避）

**现象/风险**：云上 `docs/evidence/M4-*` 是管理员手动生成、未跟踪的文件；`git merge --ff-only` 时若目标提交新增了同名文件，git 会直接中止：`error: The following untracked working tree files would be overwritten by merge`（M1.5 验收时实际撞过一次，当时先 `mv` 才合并成功）。

**本次做法**：merge 前 `mv docs/evidence/M4-* /opt/dutyflow-backup/ 2>/dev/null || true`；合并、重建、重新采集后再回传本地。

**约定**：云上 merge 前把未跟踪证据挪到 `/opt/dutyflow-backup/`；验收脚本产物统一落 `docs/evidence/`（提交前 `git add`）；更稳妥的是让证据文件名带环境/时间戳，避免与仓库内文件名撞车；升级前先备份 DB（`mysqldump`）与证据。

## 3. 当天修复提交清单

| 提交 | 时间（CST） | 对应问题 | 内容 | 回归测试 |
| --- | --- | --- | --- | --- |
| `f8833cc` | 10:11 | E1 | 三个 k3s 相关脚本显式补 `/usr/local/bin` 到 PATH；installer 兜底软链；smoke 子进程 PATH/绝对路径回退 | 无新增（脚本/手工验证） |
| `183d979` | 10:19 | E3 | 删除 `PlanRequest`，`POST /incidents/{id}/runbooks/{name}/plan` 接受空 body | +1（`test_m3.py`） |
| `35fde73` | 11:15 | E4 | worker 空转分支 `rollback()` + 非 SQLite 连接 `READ COMMITTED` + 文档 | +6（`test_m4_engine.py`） |
| `3846d75` | 14:11 | E2 | prepare HTTP 探针重试 5×2s；can-i 取最后一行 | 无新增（脚本；重跑 16/16） |
| `57e69f8` | 14:46 | E5 | `_to_dict` 用 `sanitize_for_serialization`；`api_error_detail()` 拼接 API server 错误；Nginx 同步 | +5（`test_m4_executors.py`） |
| `109ac6b` | 14:47 | E5 | 安装文档记录 rollout-undo 500 根因与升级步骤 | 文档 |
| `61adc18` | 15:28 | E10 | 登录页 5 行 proof 链 + M4 文案；事故/预案库 note-foot | 无新增（141 passed + check-login） |

测试数量变化：M4 初始 `129 passed` → `+1`（E3）→ `+6`（E4）→ `+5`（E5）→ **141 passed**（E10 时复核）。

## 4. 经验与防复发

1. **本地全绿 ≠ 云上可用**：SQLite 没有 MySQL 的 `REPEATABLE READ`；Fake K8s 没有真实 API server 的字段校验；单测是短会话而 worker 是常驻进程。上云验证必须包含「真实中间件 + 真实进程 + 真实时序」，不能只靠本地单测。
2. **常驻消费者/轮询**：每轮空转结束事务；隔离级别显式；给队列加滞后指标（最老待执行任务等待时长）与告警。
3. **外部边界的序列化与错误**：用官方 `sanitize_for_serialization`；把服务端 `Status.message` 带进错误；错误信息写不出原因 = 不可排障。
4. **环境假设要显式**：`sudo` 的 PATH、二进制绝对路径、容器 healthy、nginx 重启；脚本自检要抗瞬时状态、解析外部输出要取最后一行。
5. **验收脚本是消费者契约测试**：路径已带的参数不要在 body 重复必填；接口改动后本地 smoke 与云端 smoke 都要跑；三层（pytest / smoke / UI 重放）各管一段。
6. **云上运维纪律**：同步看 HEAD 而不只看命令输出；git 不稳用 HTTP/1.1 或 bundle；merge 前挪走未跟踪证据、备份 DB；重建后 restart nginx + 等 healthy。
7. **验收产物要交叉校验**：截图字节与报告字段、curl 状态与页面文本、公网匿名拦截与端口暴露（30002/3306/6379/6443 实测 `000`）；发现异常先怀疑缓存/采集，再怀疑产品。
8. **版本与文案同步**：每阶段收尾做一次「M 文案 grep」（登录页、页脚、note-head、note-foot、tag），避免功能到了 M4、展示还写 M3。

### 4.1 如果重来一次：M4 上云检查清单

1. 本地：`pytest -q`（141 passed）+ 关键页面/脚本自检；记下 HEAD。
2. 云上准备：`mysqldump` 备份 DB 到 `/opt/dutyflow-backup/`；`mv docs/evidence/M*-* /opt/dutyflow-backup/ 2>/dev/null || true`；核对旧 HEAD。
3. 同步：`git -c http.version=HTTP/1.1 fetch ... main && git log -1` 校验新 HEAD；失败改本地增量 bundle；合完再 `git log -1`。
4. 配置/重建：`.env` 追加 `DUTYFLOW_DATA_BIND=10.0.2.1` 等；重建 mysql/redis 并 `ss -lntp` 确认绑 `10.0.2.1`；重建 app/notifier/prometheus/alertmanager/market-query-svc/nginx；`docker compose exec app python scripts/migrate.py`；`docker compose restart nginx`；等 healthy。
5. 执行面：`export PATH=/usr/local/bin:$PATH`；`sudo bash scripts/m4_k3s_install.sh`；`sudo bash scripts/m4_k8s_prepare.sh 2>&1 | tee docs/evidence/M4-prepare.txt` → 期望 `PASS=16 FAIL=0`（有 FAIL 先看那一行，别急着重装）。
6. 验收：`export PATH=/usr/local/bin:$PATH; python3 scripts/smoke_m4.py 2>&1 | tee docs/evidence/M4-smoke.txt` → 期望 `M4 SMOKE PASSED`（约 3–5 分钟）。
7. 卡「待执行」排查顺序：`kubectl -n dutyflow get pods`（看 RESTARTS）→ `kubectl logs deploy/executor --tail=80` → `kubectl exec deploy/executor -- python -c "... SELECT ..."` 看 worker 能否查到 run → MySQL `information_schema.innodb_trx` / `processlist` 看长事务 → 检查镜像是否最新（`m4_k8s_prepare.sh` 会重新导入 `dutyflow-app:local` + rollout）。
8. 证据：`docker compose ps`、`kubectl get pods,svc,deploy -o wide`、`/healthz`、`/readyz`、30080 状态、executor/reloader/app 日志（**不要 `--previous`**）→ `scp` 回本地。
9. 截图：登录/控制台/事故/计划/审批/维护页 503/恢复 200；状态切换用新会话或缓存穿透；核对截图字节与报告字段。
10. 公网复核：8080 匿名 `/`→303、`/api/v1/incidents`→401、`/healthz` 200；30080 `/` 200 JSON；30002/3306/6379/6443 公网 `000`；审计链 `valid=true`；冻结覆盖/窗口已复位。
11. 收尾：更新 README/ROADMAP 状态、写验收记录、提交并 push；`git status --short` 干净（日志类证据 `git add -f`）。

## 5. 当天遗留（非错误，但别忘）

1. **云上未重建 app**：`61adc18` 的文案修复还没上云；`docker compose up -d --build app && docker compose restart nginx` 后登录页才会显示 M4 proof 链，01 号截图建议重截（其余截图不受影响）。
2. **安全组收紧**：当前入方向 30080、8080、SSH(22, `0.0.0.0/0`)、ICMP、HTTP(80)；RDP(3389) 已删；30002/3306/6379/6443 公网实测不可达（`000`）。SSH 限源与 HTTP(80) 收紧留到演示前处理；**改 SSH 前先另开一个 SSH 会话验证新规则**。
3. **演示数据**：保留 run `#7`（已过期，E4 见证）、`#8`（已回滚止损，E5 见证）、`#9` succeeded、`#10` 已回滚止损、`#11/#12/#13`（验收重放）作为真实台账；验收前不要清。
4. **30080 无缓存头**：演示形态可接受；若未来做正式入口，加 `Cache-Control: no-store` 或版本化路径。
5. **管理面暴露**：公网只开 8080（控制台）与 30080（K8s 行情入口），控制台账号密码仍是演示凭据，勿用于真实数据。

## 6. 证据索引

- 云端终端证据（`docs/evidence/`）：`M4-smoke.txt`、`M4-prepare.txt`、`M4-k8s-workloads.txt`、`M4-k8s-nodes.txt`、`M4-compose.ps.txt`、`M4-entry-status.txt`、`M4-healthz.json`、`M4-readyz.json`、`M4-executor.log`、`M4-reloader.log`、`M4-app.log`；
- 云端截图（`docs/evidence/ui/cloud-m4/`，20 张 + `capture-report.json`）：01 登录、02 控制台、03 控制台移动端、04–14 计划/审批/执行全流程、15/18 关闭维护页、16/17 维护页 503、19 恢复 200 JSON、20 事故详情；
- 正式验收记录：[docs/evidence/M4-cloud-acceptance.md](evidence/M4-cloud-acceptance.md)；
- 部署/排障手册：`docs/M4-EXECUTOR.md` §13、`docs/M4-K3S-INSTALL.md` §11–§12；
- 相关提交：`f8833cc`、`183d979`、`35fde73`、`3846d75`、`57e69f8`、`109ac6b`、`61adc18`（`git show <hash>` 可看逐行 diff 与提交说明）。

---

*本文是 2026-12-28 当天的故障复盘；正式验收结论、公网复核与完整截图见 [docs/evidence/M4-cloud-acceptance.md](evidence/M4-cloud-acceptance.md)。*
