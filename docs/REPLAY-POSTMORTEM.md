# 回放与复盘：事故回放、复盘生成与证据包导出

> 阶段：回放与复盘｜日期：2026-12-29｜状态：已实现并完成云端验收（本地测试、截图与 `smoke_m5.py` 通过；云上 `a3e0865`；见第 11 节与 [回放与复盘云端验收](evidence/M5-cloud-acceptance.md)）
> 前置：首版到执行器阶段已交付并完成云端验收（见 [EXECUTOR.md](EXECUTOR.md)、[evidence/M4-cloud-acceptance.md](evidence/M4-cloud-acceptance.md)）。

## 1. 这一阶段解决了什么

执行器结束时，DutyFlow 已经能把一次告警变成「建档 → 确认 → 计划 → 四眼审批 → 执行 → 验证/自动回滚」的完整处置，并把每一步写进审计链。但事故结束之后还有三个断点：

1. **无法还原现场**：时间线、审批记录、执行步骤、审计明细分散在 5 个页面/表里，事后只能靠回忆串故事；
2. **复盘靠文档模板手填**：影响范围、时间线、处置动作、验证证据要人工抄一遍，漏项和编造都没人发现；
3. **证据不能整体交付**：审计链是一条哈希链，但拿不出「一份可离线校验的证据包」给主管、审计或面试官看。

回放与复盘的答案：**把一次事故的全部记录按时间轴重放，把复盘拆成「系统自动事实 + 必须人工填写的判断」，再把两者连同审计链校验结果打成带 SHA-256 manifest 的证据包。**

三个设计原则贯穿始终：

- **回放是记录重放，不是重新执行**：只读事件、审批、步骤、审计行，不触发任何 K8s / Nginx / HTTP 动作；页面不自动刷新，读取不追加审计（`smoke_m5.py` 有断言）。
- **缺项就写「待补充」，不编造**：根因、影响补充、处置复盘、改进项、复盘负责人 5 项必须人工填写；系统只写可从库中证实的事实，缺项在页面、Markdown、证据包 manifest 三处显式标 `待补充`。
- **先验证，再导出**：每次导出都重新校验整条审计链，把 `audit_valid_at_export`、`broken_at` 写进 manifest 与导出记录；篡改后导出会标 `invalid` 并定位断点，而不是假装无事。

## 2. 能力总览

| 能力 | 入口 | 说明 |
| --- | --- | --- |
| 复盘台账 | `GET /replay` | 所有事故的复盘进度（已完成 / 待补充 N 项 / 未填写）、最近证据包导出、整链校验状态；导航「回放与复盘」 |
| 逐步回放 | `GET /incidents/{id}/replay` | 五层时间线（事件/审批/执行/治理/审计）、UTC + CST 双时区、上一步/播放/下一步/显示全部、←/→/空格键盘、层筛选；只读回放 |
| 回放数据 | `GET /api/v1/incidents/{id}/replay` | 完整 JSON：incident、timeline、layers、runs（含快照）、audit 校验、postmortem、exports |
| 人工复盘 | 回放页「复盘记录」表单；`PUT /api/v1/incidents/{id}/postmortem` | 5 个字段（4 段文本 + 负责人）；值班员/管理员可写，审批人只读；写 `postmortem.updated` 审计 |
| 复盘 Markdown | `GET /api/v1/incidents/{id}/postmortem.md`（`?download=1` 附件） | 8 节：摘要 / 影响范围 / 时间线 / 根因 / 处置动作与验证 / 审计与证据 / 改进项 / 缺失项；可直接作为作品集附件 |
| 证据包 | `GET /api/v1/incidents/{id}/evidence?format=json|zip`（`?download=1`） | 7 个文件 + manifest；导出时重校验整链、写导出记录与 `evidence.exported` 审计 |

## 3. 回放：数据从哪来、怎么排、怎么分层

### 3.1 数据来源

`app/services/replay.py::build_replay(db, incident)` 聚合：

- `incident_events` → **event** 层（事故建档、收到告警、确认接手、事故恢复、告警恢复等非 `runbook_*` 事件）；
- `runbook_runs` + `runbook_approvals` + 审批/执行时间字段 → **approval** 层与 **execution** 层；
- `audit_logs`（`incident_id` 为 NULL 的冻结覆盖/清除，在事故存续窗口内）与 `incident_id` 命中的复盘/导出审计 → **governance** 层；
- `audit_logs`（`incident_id` 命中的全部行）→ **audit** 层（含 `payload`、`prev_hash`、`entry_hash`）。

不新增业务表；回放完全由已落库的首版到执行器阶段数据 + 回放与复盘的复盘/导出/审计推导，旧事故在迁移 005 后立即可回放。

### 3.2 五层模型

| 层 | key | 内容 | 说明 |
| --- | --- | --- | --- |
| 事件 | `event` | 告警与事故状态事件 | tone 按 `EVENT_TONES`；系统/用户 actor |
| 审批 | `approval` | 生成处置计划 → 提交四眼审批 → 每票（通过 N/quorum 或驳回）→ 四眼审批通过 / 驳回 / 过期 | 每票单独一条；含审批意见、quorum、30 分钟窗口、break-glass 标记 |
| 执行 | `execution` | 请求执行 → 执行器开始执行 → 每步（step/verify/rollback）→ 终态 | 每步带结果、耗时、验证样本；终态：执行完成并通过验证 / 验证未通过，自动回滚止损 / 执行失败，需人工介入；未触发的回滚步骤标 skipped 并注明「未触发回滚 / 前置步骤失败，未执行」 |
| 治理 | `governance` | 事故存续窗口内的冻结覆盖/清除审计 + 本事故的 `postmortem.updated`、`evidence.exported` | 冻结覆盖审计的 `incident_id` 为 NULL，因此按时间窗归属；事故恢复后窗口关闭 |
| 审计 | `audit` | `incident_id` 命中的全部审计行 | 单独成层、默认不在「全部」中展示，避免哈希明细淹没处置叙事；含 `payload` 与短哈希 |

- 「全部」= 叙事层 = `event + approval + execution + governance`（**不含 audit**）；审计层单独筛选。`layers` 返回 `all`（=narrative_count）与 5 个层计数，页面顶部的 chip 即由它渲染。
- `postmortem.updated`、`evidence.exported` 两条审计同时出现在「治理」与「审计」两层：前者是叙事视角，后者是哈希视角，**不是重复记录**。
- 本地样例（2026-12-29，dev.db）：事故 #1 `INC-20261225-C746F8` 共 **35** 条 = 叙事 **22**（事件 4 / 审批 5 / 执行 9 / 治理 4）+ 审计 **13**；事故 #2 `INC-20261225-E65773`（回滚演练）共 **32** 条 = 21 + 11；事故 #3 共 29 条。

### 3.3 排序与双时区

- 排序键：`(at_utc, layer_order, seq)`，`layer_order = event 0 < approval 1 < execution 2 < governance 3 < audit 4`；同一秒内先叙事、后审计，层内按业务 seq / id 稳定排序。
- 每条时间线同时带 `at`（UTC ISO Z）、`at_utc`、`at_cst`（固定 UTC+8，`app/timeutil.py`）；页面左侧同时显示 UTC 与 CST 两行时间，页头注明「时间线双时区显示」、页脚「所有时间均为 UTC / CST」。
- 已知限制：CST 为固定 `timezone(timedelta(hours=8))`，不依赖系统 tzdata；中国无夏令时，当前场景正确。

### 3.4 条目内容

每条 item 结构：`id`（`evt-N` / `plan-{run_no}` / `req-{run_no}` / `vote-{approval_id}` / `step-{step_id}` / `gov-{audit_id}` / `aud-{audit_id}` …）、`layer`、`layer_label`、`kind`、`at`/`at_utc`/`at_cst`、`title`、`detail`、`actor`、`actor_label`、`tone`、`run_no`、`runbook_name`、`facts[]`、`samples[]`（执行步骤的 HTTP 验证样本最多 5 条：尝试次数/状态/耗时/是否通过/错误）、`step`（阶段/状态/动作/目标/错误/耗时）、`audit`（id/action/action_label/entry_hash/prev_hash/payload）。

`incident.counts` 同步给出 `events/runs/steps/approvals/audit`，`runs` 是带 `snapshot` 的完整计划详情（含审批记录、步骤、`result`），`audit` 是 `verify_audit_chain` 的实时结果（`valid/entries/incident_entries/broken_at/reason/chain_tip`），`postmortem` 为复盘视图，`exports` 为最近 10 条导出记录。

### 3.5 只读语义

- `build_replay` 只读；`GET /replay`、`/incidents/{id}/replay`、`/replay` API、`postmortem.md` 均不写审计、不改事故/计划状态；
- `smoke_m5.py` 第 3 步专门断言：读取前后整链 `entries` 不变；
- 回放页 **不设置** `data-watch-url`，避免 15s 自动刷新打断播放；`smoke_m5.py` 第 4 步断言 HTML 中无 `data-watch-url`；
- 回放页顶部固定免责声明：「回放是记录重放，不是重新执行」，并在说明区强调不会触发任何 K8s / Nginx 动作。

## 4. 复盘：自动事实 + 人工判断 + 待补充

### 4.1 人工字段与校验

`app/services/postmortem.py`：

| 字段 | 标签 | 限制 |
| --- | --- | --- |
| `impact_note` | 影响补充 | ≤ 4000 字符 |
| `root_cause` | 根因分析 | ≤ 4000 字符 |
| `response_review` | 处置复盘 | ≤ 4000 字符 |
| `action_items` | 改进项 | ≤ 4000 字符 |
| `owner` | 复盘负责人 | ≤ 64 字符 |

- `PUT /api/v1/incidents/{id}/postmortem` 使用 `PostmortemBody`（`extra="forbid"`）：未知字段 422；超长 422；**未出现的字段保持原值，空串表示清空**；
- 表单 POST `/incidents/{id}/postmortem` 走 `_read_form`（`FORM_MAX_BYTES = 16 * 1024`，超限 413）：4 个 textarea + `owner` 输入框；
- 保存时只写变化字段；**内容完全相同 → 不写库、不写审计**（`changed_fields=[]`），可安全重复提交；
- 写 `postmortem.updated` 审计：`incident_no`、`created`、`updated_fields`、`updated_labels`、`missing_fields`、`missing_labels`、`owner`、`ip`；事故状态不变；
- 权限：`PUT` 与表单 POST 需 `operate`（requester / admin）；审批人 `PUT` → 403，表单 → 303 `?notice=forbidden_role#postmortem`；只读角色看到只读视图与「当前角色只读查看；保存复盘需要值班员或管理员」提示，不渲染表单。

### 4.2 缺失项与台账状态

- `missing_fields(data)` 按固定顺序 `impact_note → root_cause → response_review → action_items → owner` 返回未填项；`missing_labels` 返回中文标签；
- `MISSING_MARK = "待补充"`；
- `/replay` 台账状态：`has_record` 且无缺项 → **已完成**（ok）；有记录但有缺项 → **待补充 N 项**（warn，并列出缺项标签）；无记录 → **未填写**（neutral）；
- 台账统计：事故总数 / 待补充（= 未填写 + 待补充 N 项）/ 复盘已完成 / 证据包导出总次数；
- 本地样例：7 条事故 → 已完成 1（#1）、待补充 3 项 1（#2：缺处置复盘/改进项/复盘负责人）、未填写 5；导出 4 次。

### 4.3 复盘 Markdown（8 节）

`GET /api/v1/incidents/{id}/postmortem.md`（`?download=1` 时 `Content-Disposition: attachment; filename="dutyflow-postmortem-{incident_no}.md"`）：

1. 摘要（事故编号/标题/服务/级别/状态/时间/用时/告警数/计划数/步骤数/证据数）；
2. 影响范围（2.1 记录可证实的事实：服务、生命周期、首响/恢复时间、处置计划、审计存证；2.2 影响补充（人工））；
3. 时间线（叙事层逐条；审计层不混入正文，但会标「审计存证 N 条 · 整链 M 条」）；
4. 根因分析（人工；未填 → `> 待补充：根因分析尚未填写，由复盘负责人补充；系统不编造。`）；
5. 处置动作与验证（5.1 处置复盘（人工）；5.2 处置计划与审批（自动：计划/状态/审批人/执行器/验证结论）；5.3 执行步骤与验证样本（自动：阶段/步骤/动作/结果/耗时/目标的**连续表格**；表格之后单独列出 `**验证样本：**`，每步一条如 `- 验证 /quote 可查询：#1 HTTP 200 / 120ms / 通过`，完整样本见 `runs.json`））；
6. 审计与证据（整链校验 `**有效**` / `**无效**（异常位置 broken_at=#id）`、本事故审计条数、链尾、导出记录、manifest 摘要）；
7. 改进项（人工）；
8. 缺失项（无缺项 → 「无：复盘人工字段已填写完整。」）。

### 4.4 审计与时间线

- 复盘保存写 `postmortem.updated`（`incident_id` 绑定）；该审计同时进入回放的治理层与审计层；
- 回放页的 notice：`postmortem_saved`（已保存复盘）/ `postmortem_invalid`（复盘内容不符合要求）/ `forbidden_role`（权限不足）；
- `AUDIT_ACTION_LABELS` 新增：`postmortem.updated`=更新复盘、`evidence.exported`=导出证据包；`EVENT_TYPE_LABELS` 无需新增（回放与复盘不写新时间线事件）。

## 5. 证据包与完整性校验

### 5.1 7 个文件

`app/services/evidence.py::build_evidence_bundle(...)` 生成（顺序固定）：

| 文件 | kind | 内容 |
| --- | --- | --- |
| `incident.json` | `incident` | 事故档案、告警载荷与生命周期、状态计数 |
| `timeline.json` | `timeline` | 回放时间线（UTC/CST 双时区、各层条目、layers 计数、disclaimer） |
| `runs.json` | `runs` | 处置计划、审批、步骤与验证样本快照 |
| `audit_incident.json` | `audit` | 与事故绑定的审计行（payload 与哈希） |
| `audit_chain.json` | `audit` | 整链审计行 + `audit_chain_state` 状态行（含 `missing` 标记） |
| `audit_verify.json` | `audit` | 导出时点的整链校验结果 |
| `postmortem.md` | `markdown` | 复盘 Markdown（自动事实 + 人工字段） |

`audit_chain.json` 每条含 `payload_canonical`、`created_at_material`（复算材料）与算法说明 `sha256(prev_hash|action|actor|incident_id|payload|created_at_iso)`，可离线复算。

### 5.2 manifest 与哈希规则

- `export_no = EV-{YYYYMMDD}-{6位大写HEX}`（唯一索引，冲突重试）；
- `manifest` 字段：`schema="dutyflow.evidence/v1"`、`export_no`、`generated_at(_utc/_cst)`、`generated_by`、`incident{...}`、`files[7]{path,kind,bytes,sha256,description}`、`file_count=7`、`bundle_bytes`、`bundle_sha256`、`audit{valid,entries,broken_at,reason,checked_at,incident_entries,chain_tip,algorithm}`、`audit_valid_at_export`、`missing_fields`、`missing_labels`、`evidence{runs,timeline_items,narrative_count,postmortem_markdown_bytes}`、`notes[]`；
- **文件哈希**：每个文件 UTF-8 字节的 SHA-256；
- **`bundle_bytes`** = 7 个文件字节数之和（不含 manifest）；
- **`bundle_sha256`** = `sha256(concat("path\0sha256\n"))`（按文件清单顺序）；
- **`manifest_json`** = `canonical_json(manifest)`（key 排序、无多余空白）；`manifest_sha256 = sha256(manifest_json)`；**manifest 内部不存 `manifest_sha256` 自身**，它随响应顶层、导出记录、`evidence.exported` 审计载荷一起保存；
- 校验方法（写入 manifest.notes 与页面说明）：对清单内每个文件按 UTF-8 复算 SHA-256，核对 `file_count` 与 `bundle_sha256`；再核对 `manifest_sha256`。

### 5.3 导出时校验与完整性

- 导出时先调用 `verify_audit_chain`，把 `audit_valid_at_export`、`audit.valid/broken_at/reason/entries/chain_tip` 写进 manifest 与 `audit_verify.json`；
- **篡改后导出**：若某条审计 payload 被改，`verify` 在 `broken_at=#id` 处失败 → manifest `audit.valid=false`、`broken_at=#id`；导出仍生成（可交给审计取证），但记录、页面、Markdown 全部标「整链校验未通过 / 断点 #id」；
- **状态行缺失**（`audit_chain_state` 被整行删除但仍有记录）：`append_audit` 抛 `AuditChainIntegrityError`；导出捕获后继续落库，写 `audit_append_skipped=True`，manifest 与导出记录标明「本次未追加 evidence.exported 审计」，不重建链头；
- `audit_valid_at_export` 表示「导出那一刻」的校验结果；导出后新增的审计（如本次 `evidence.exported`）不改变该字段，但导出记录与 manifest 的哈希在导出后不可被悄悄改动（页面只读展示；导出记录只增不改）。

### 5.4 导出记录与审计

- 落 `evidence_exports` 表：`export_no`、`incident_id/incident_no`、`generated_by`、`generated_at`、`format`（json/zip）、`file_count`、`bundle_bytes`、`bundle_sha256`、`manifest_sha256`、`manifest_json`、`audit_valid`、`audit_entries`、`audit_broken_at`、`audit_checked_at`、`audit_append_skipped`、`missing_fields_json`；
- 追加 `evidence.exported` 审计：`incident_no`、`export_no`、`format`、`file_count`、`bundle_bytes`、`bundle_sha256`、`manifest_sha256`、`audit_valid_at_export`、`audit_entries_at_export`、`broken_at`、`missing_fields`、`ip`；
- `GET /evidence` 有副作用（落记录 + 写审计）是**有意设计**：导出本身是「取证动作」，必须留痕；页面按钮带二次确认文案「导出会重新校验审计链，并追加一条 evidence.exported 审计与导出记录；是否继续？」；
- 导出是只读登录用户都可执行（值班员/审批人/管理员），不限制角色；写操作只有 `PUT /postmortem` 与表单 POST。

## 6. 页面与交互

设计语言延续 Ops Ledger（深墨绿侧栏 + 暖石纸底 + 铜色强调 + 等宽编号/时间），不引入任何新依赖。

### 6.1 复盘台账（`GET /replay`）

- 页头：`POSTMORTEM LEDGER / 复盘台账`、标题、说明「把事故回放、人工复盘与证据包放在同一本账上：回放是记录重放，不是重新执行」、双时区提示、日期卡、整链校验徽标、只读回放徽标；
- 4 个统计：事故总数 / 待补充 / 复盘已完成 / 证据包导出；
- 台账表：事故编号、事故/服务、状态、复盘状态（含缺项标签）、最近导出（编号/时间/次数）、整链校验；≤760px 卡片化；
- 右栏：审计链（已存证条数、链尾、校验徽标、查看整链校验 JSON）、回放与复盘说明（3 条原则 + 回放与复盘说明）。

### 6.2 回放与复盘页（`GET /incidents/{id}/replay`）

自上而下：

1. `detail-top`：返回事故档案 / 复盘台账 / 刷新本页 / 回放 JSON；
2. `detail-head`：事故编号、级别、状态、只读回放 tag、标题、summary；meta-strip（服务/来源/发生时间/最近更新）；右侧 `lifecycle-card`（时长/状态）+ 索引卡（回放条数 / 审计条数 / 计划和执行步骤 / 整链校验）；
3. 免责声明（深色 band）：「回放是记录重放，不是重新执行」+ 只读说明；
4. **逐步回放**（`#replay`）：层 chip（全部 22 / 事件 4 / 审批 5 / 执行 9 / 治理 4 / 审计 13）+ 控制条（上一步 / 播放·暂停 / 下一步 / 显示全部 / 进度 6/22）+ 说明文案 + 时间线；
5. **复盘记录**（`#postmortem`）：状态 tag（复盘已完成 / 待补充 N 项 / 未填写）+ 下载复盘 Markdown；左侧自动事实（01 事实摘要、02 处置动作、03 验证与回滚证据、04 自动生成说明）；右侧人工复盘表单（值班员/管理员）或只读视图（审批人）+ 字段说明 + 保存按钮 + 最近更新时间；
6. **证据包与整链校验**（`#evidence`）：左=审计链整链校验（整链记录 / 本事故绑定 / 链尾条目 / 链尾哈希 / 公式 / 校验时间）、最近导出（只增不改，最多 10 条；每条含导出编号、整链 tag、BUNDLE/MANIFEST 哈希前 16 位、格式、文件数、大小、操作者、时间）；右=导出卡片（ZIP 主按钮、JSON 次按钮、每次导出追加审计说明、7 文件清单与校验方法）；
7. 底部返回栏。

### 6.3 播放器（纯前端，无框架、无外链）

`app/static/app.js::initReplay()`：

- 数据全部来自服务端渲染好的 `<li data-replay-item data-layer data-tone>`，JS 只做显隐与当前项高亮，不重新请求；
- 初始状态：**显示全部**（「全部」= 非审计的叙事项；`审计` chip 才单独显示审计层）；`?` 无参数不自动播放；
- 播放：每 900ms 前进一步，到末尾自动停；按钮文案在「播放/暂停」间切换，`aria-pressed` 同步；`prefers-reduced-motion` 下动画降级；
- 上一步/下一步：按当前层过滤后的可见项走；当前项滚动到视口内；
- 显示全部：跳到当前层最后一步，按钮禁用；
- 层 chip：切换后重置到末尾并显示该层全部项（审计层显示 13 条并改说明文案）；
- 键盘：不在输入框内时 `←`/`→` 上一步/下一步，空格播放/暂停；
- 无 JS 降级：模板默认渲染所有条目且不隐藏，`<noscript>` 场景下可静态阅读全部时间线；
- 不回写 URL、不改变服务端状态；页脚文案实时反映「已回放至 N / M 步 · 共 T 条记录（含审计层）」或「回放到此结束 …」。

### 6.4 移动端

- `≤760px`：台账行卡片化（事故编号+状态、标题、元信息、复盘状态、导出），无横向溢出（390 宽下 `scrollWidth == clientWidth`）；
- 回放页：层 chip 换行、控制条 2 列、时间线转为单列（时间列在上、节点与内容在右）；
- 复盘表单与证据包在移动端单列堆叠；导出按钮全宽；
- 移动端导航 5 项：值班台 / 处置预案 / 审批队列 / 回放与复盘 / 审计链（`console_base.html`；桌面侧栏「NEXT / 后续阶段」占位删除，回放与复盘成为正式导航项）。

## 7. API

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/v1/incidents/{id}/replay` | 登录 | 回放 JSON（分层时间线/双时区/runs/audit/postmortem/exports）；404 `incident not found`；只读 |
| GET | `/api/v1/incidents/{id}/postmortem.md` | 登录 | Markdown；`?download=1` 返回附件头；只读 |
| PUT | `/api/v1/incidents/{id}/postmortem` | requester / admin | 保存人工字段；422 校验；返回 `changed_fields/missing_fields/markdown_path` 等；写 `postmortem.updated`；无变化不写审计 |
| GET | `/api/v1/incidents/{id}/evidence?format=json\|zip` | 登录 | 导出；`format` 仅 json/zip（否则 422）；`?download=1` 附件；**有副作用**：重校验审计链 + 写导出记录 + `evidence.exported` 审计 |

页面路由：`GET /replay`、`GET /incidents/{id}/replay`、`POST /incidents/{id}/postmortem`（表单，303 回放页）。

JSON 响应形态：
- replay：`{generated_at, generated_at_utc, generated_at_cst, disclaimer, incident, timeline[], layers[], narrative_count, runs[], audit{}, postmortem{}, exports[]}`；
- evidence JSON：`{schema:"dutyflow.evidence.response/v1", export_no, incident_id, incident_no, format, generated_at(_utc/_cst), generated_by, audit, audit_append_skipped, missing_fields, missing_labels, file_count, bundle_bytes, bundle_sha256, manifest_sha256, manifest, manifest_json, files{path: text}}`；
- evidence ZIP：8 项 = 7 文件 + `manifest.json`（内容即 `manifest_json`）。

## 8. 数据模型与迁移 005

`sql/005_m5_postmortem.sql`（MySQL 8.0 方言；SQLite 由 `create_all` 建表）：

| 表 | 关键列 | 说明 |
| --- | --- | --- |
| `incident_postmortems` | `incident_id`（UNIQUE，FK CASCADE）、`impact_note`、`root_cause`、`response_review`、`action_items`、`owner`、`created_by/at`、`updated_by/at` | 每事故一条复盘；空记录不落库（首次保存才 insert） |
| `evidence_exports` | `export_no`（UNIQUE）、`incident_id`（FK CASCADE）、`incident_no`、`generated_by/at`、`format`、`file_count`、`bundle_bytes`、`bundle_sha256`、`manifest_sha256`、`manifest_json`、`audit_valid`、`audit_entries`、`audit_broken_at`、`audit_checked_at`、`audit_append_skipped`、`missing_fields_json` | 导出记录只增不改；`manifest_json` 保存整份 manifest 便于核对 |

- 迁移：`scripts/migrate.py` 依次应用 `001`–`005`；测试 `tests/test_m2.py::_iter_sql_files` 已更新为 5 个文件；
- 回填：无需回填（新表）；旧事故在首次访问回放时即时计算；`audit_chain_state` 已由 004 建立；
- 删除事故：`incident_id` FK CASCADE 会一并删复盘与导出记录（测试夹具 drop_all 覆盖）。

## 9. 配置项

回放与复盘**没有新增环境变量**：复用 `DATABASE_URL`、`REDIS_URL`、`SESSION_*`、`ADMIN_*`、`FORM_MAX_BYTES`（代码常量 16 KB）等既有配置；无新服务、无新容器、无新端口、无新镜像。

## 10. 本地验证（2026-12-29）

### 10.1 pytest

`.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider` → **154 passed, 1 warning**（17.45s）。

| 范围 | 用例数 | 说明 |
| --- | --- | --- |
| 首版 / 登录与界面 / 告警与通知 / 审批与冻结 / 执行器 | 6 + 9 + 24 + 13 + 89 | 既有回归 |
| 回放与复盘（`tests/test_m5_replay.py`） | 13 | 回放分层/排序/双时区/只读/无 JS 降级与无自动刷新；回滚演练样本与 skipped 回滚步骤；台账三种复盘状态；PUT 权限/422/超长/幂等/清空/审计；表单 303（saved/invalid/forbidden）与只读页；Markdown 待补充→补齐与下载头；JSON manifest 哈希重算、审计+导出记录；ZIP 8 项与 manifest 字节一致；篡改→invalid+broken_at；删状态行→`audit_append_skipped`；format 校验/404/401 |

### 10.2 smoke_m5.py（10 步，仅标准库，py3.9 兼容）

本地 uvicorn（`127.0.0.1:8000`，SQLite + memory 后端）两次通过：

- `python scripts/smoke_m5.py --base-url http://127.0.0.1:8000 --incident-id 1` → `SMOKE PASSED`：事故 #1 `INC-20261225-C746F8`；回放 41 条 = 叙事 25 + 审计 16（含本次保存与导出新增）；JSON `EV-20261229-F2A23E`、ZIP `EV-20261229-5BE3AA`；最终 entries=134；
- 自动挑选 → `SMOKE PASSED`：选中最新含执行步骤的 #3 `INC-20261225-61D1F6`（failed run，29 条 = 叙事 19 + 审计 10）；JSON `EV-20261229-139128`、ZIP `EV-20261229-7AB671`；最终 entries=142。

步骤：healthz/readyz + 匿名拦截 → 登录管理员并挑选事故 → 回放 API 分层/计数/排序/时区/只读 → 页面/台账/事故入口/Markdown → 审批人只读与 403/303 → oncall 保存复盘（422→补齐→审计+1→幂等→表单→Markdown 完整）→ JSON 证据（7 文件哈希、manifest、审计、记录、entries+1）→ ZIP 证据（8 项、哈希重算、与审计一致、entries+1）→ format/404 → 登出旧 cookie 拦截 + 最终整链校验。

> 说明：smoke 会写复盘（内容带 run 时间戳，首次一定变化）、每次导出各追加一条审计与导出记录；不影响事故/计划状态、不触发 K8s/Nginx；重复运行安全（第二次相同复盘不再写审计；导出继续追加）。本地 dev.db 已被 smoke 写入复盘与导出记录；`m5-*.png` 截图为写入前状态（seed_m5 后），仍作为界面证据保留。

### 10.3 本地截图（11 张，`docs/evidence/ui/`）

`m5-replay-index-desktop.png`、`m5-replay-all-desktop.png`、`m5-replay-step-desktop.png`、`m5-replay-audit-layer-desktop.png`、`m5-postmortem-desktop.png`、`m5-evidence-desktop.png`、`m5-postmortem-readonly-desktop.png`、`m5-replay-index-mobile.png`、`m5-replay-mobile.png`、`m5-postmortem-mobile.png`、`m5-evidence-mobile.png`。采集脚本 `.preview/capture-m5.mjs`（不进仓库）无 console 错误、无失败请求；移动端 390px 无横向溢出；回放页无 `data-watch-url`。

本地 seed（`.preview/seed_m5.py`，不进仓库）：事故 #1 完整复盘 + 导出 zip/json；#2 部分复盘（待补充 3 项）+ 导出 json；#3 未填写 + 导出 zip；#4–#7 未导出。

## 11. 云端部署与验收

云上已验收：`/opt/dutyflow` @ `a3e0865`（2026-12-29；见本节与 [evidence/M5-cloud-acceptance.md](evidence/M5-cloud-acceptance.md)）。回放与复盘不改 Compose 服务数、不加端口、不加环境变量；升级只需重建 **app** 镜像、重启 **nginx**、应用迁移 **005**。以下为首次上云时执行的步骤，保留作为升级/回滚参考。

### 11.1 同步代码与备份

```bash
cd /opt/dutyflow
mkdir -p /opt/dutyflow-backup
# 1) 备份数据库
docker compose exec -T mysql sh -c 'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction dutyflow' > /opt/dutyflow-backup/dutyflow-$(date +%Y%m%d-%H%M).sql
# 2) 云上未入库的历史证据先挪走，避免 ff-only merge 被未跟踪文件挡住
mv docs/evidence/M4-* /opt/dutyflow-backup/ 2>/dev/null || true
# 3) 同步代码（GitHub 偶发 HTTP/2 断流，固定 HTTP/1.1；失败先看 git log -1，别急着重建）
git -c http.version=HTTP/1.1 fetch https://github.com/2088194197-boop/dutyflow.git main && git merge --ff-only FETCH_HEAD
git log --oneline -1   # 确认 HEAD 已更新（与本地 git log 一致）
```

> 若 `git fetch` 仍超时：在本地 `git bundle create D:\dsh\dutyflow-m5.bundle main "^c66419c"` → `scp` 到 `/opt/` → 云上 `git fetch /opt/dutyflow-m5.bundle main:refs/remotes/bundle/main && git merge --ff-only bundle/main`（与执行器上云同一套兜底）。

### 11.2 重建 app、重启 nginx、迁移 005

```bash
docker compose up -d --build app            # 重建 app 镜像（新代码/模板/CSS/JS/sql/005）
docker compose restart nginx                # 必须：nginx 缓存了旧 upstream IP，否则 502
docker compose exec app python scripts/migrate.py   # 应只应用 005_m5_postmortem.sql
curl -sS http://127.0.0.1:8080/readyz; echo    # database/dedupe 均 ok
```

验收前可顺手确认：`curl -sS http://127.0.0.1:8080/login | grep -o 'app\.css?v=[0-9]*'` 应为 `app.css?v=10`，登录页页脚含「回放 · 复盘 · 证据包」。

### 11.3 冒烟：`smoke_m5.py`（约 40–90 秒）

```bash
cd /opt/dutyflow
export PATH=/usr/local/bin:$PATH
python3 scripts/smoke_m5.py 2>&1 | tee docs/evidence/M5-smoke.txt   # 提示输入管理员 opsadmin 密码（不回显）
```

- 默认自动挑选最新且含执行步骤的事故（云端应为 `#14`，执行器演练事故，含 rolled_back 与 close-maintenance 计划）；也可 `--incident-id 14` 指定；
- 预期 10 步全部通过并打印 `SMOKE PASSED`；
- **不要**再跑 `smoke_m3.py`/`smoke_m4.py` 作为回放与复盘验收；smoke_m5 不触发 k3s 动作，不新增事故/计划，只会：写所选事故的复盘（5 字段）、导出 JSON 与 ZIP 各一次（产生 2 条导出记录与 3 条审计）、登录/登出 4 次；
- 失败排查：见第 12 节。

### 11.4 浏览器人工验收（建议 6 条）

1. 登录 `opsadmin` → 侧栏出现「回放与复盘」，点进 `/replay`：7+ 条事故、复盘状态（已完成/待补充/未填写）、导出次数；
2. 打开 `#14` 或任意含执行步骤的事故 →「回放与复盘」：看到五层 chip（全部/事件/审批/执行/治理/审计）、上一步/播放/下一步/显示全部；点播放/→ 逐步推进，点「审计 13」只显示审计层，页脚计数同步；
3. 滚动到「复盘记录」：系统自动事实（摘要/处置动作/验证与回滚证据）与人工表单；确认 `smoke_m5` 写入的复盘已回显，下载「复盘 Markdown」检查 8 节与「审计链校验：**有效**」；
4. 滚动到「证据包与整链校验」：整链校验通过、最近导出出现 smoke 的 JSON 与 ZIP 记录；点「导出证据包（ZIP）」确认后下载，解压应得 7 文件 + `manifest.json`；
5. 用 `approver2` 登录打开同一事故：复盘区为只读（无表单），直接访问 `PUT` 会被 403（可选）；
6. 手机宽度/响应式抽查 `/replay` 与回放页无横向溢出；确认 30080 入口仍正常（`/` 200 JSON 或维护页 503，取决于当前 ConfigMap）。

### 11.5 证据归档与回传

```bash
cd /opt/dutyflow
mkdir -p docs/evidence
docker compose ps > docs/evidence/M5-compose-ps.txt
curl -sS http://127.0.0.1:8080/healthz > docs/evidence/M5-healthz.json
curl -sS http://127.0.0.1:8080/readyz > docs/evidence/M5-readyz.json
docker compose logs --tail=120 app > docs/evidence/M5-app.log
ls -lh docs/evidence/M5-*
```

再把 `M5-*` 证据 `scp` 回本地 `docs\evidence\`；助手随后用无头 Edge 对公网做云端重放截图（`docs/evidence/ui/cloud-m5/`：台账、回放 step/audit 层、复盘、证据包、移动端等），写 `docs/evidence/M5-cloud-acceptance.md`，更新 README 并提交。

### 11.6 回滚

- 代码回滚：`git checkout c66419c`（回放与复盘上线前的执行器验收版本）→ `docker compose up -d --build app` → `docker compose restart nginx`；
- 数据库：005 只新增两张表，不修改旧表；回滚代码后新表闲置无害；如需彻底还原，用 11.1 的备份恢复（`mysql ... < /opt/dutyflow-backup/dutyflow-*.sql`）；
- 云上旧证据在 `/opt/dutyflow-backup/`，不会被覆盖。

## 12. 排障

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| 重建 app 后 502 | nginx 缓存旧 upstream IP | `docker compose restart nginx` |
| `/replay` 或回放页 404 | 未迁移 005 / 未重建 app（旧镜像无回放路由） | 先 `up -d --build app` 再 `migrate.py`；确认 `docker compose exec app python -c "from app.models import IncidentPostmortem"` |
| 登录后看不到「回放与复盘」 | 旧模板缓存/旧镜像 | 确认 `app.css?v=10`，`docker compose up -d --build app` 后 `restart nginx`；清浏览器缓存/强刷 |
| 回放全部条目都显示、点击无反应 | 旧 `app.js` 被浏览器缓存（StaticFiles 无 Cache-Control） | 确认 URL 为 `app.js?v=10`；强刷或清缓存；`smoke_m5` 会校验 HTML 里 6 个 chip 与控件 |
| `smoke_m5` 报「没有带执行步骤的处置计划」 | 云端尚无执行器演练（run 无 steps）或指定了旧事故 | 用默认自动挑选（会选 #14/#12）或 `--incident-id` 指向含执行的事故；必要时先跑一次 `smoke_m4.py` |
| `PUT /postmortem` 422 | 未知字段 / 超 4000 字 / owner 超 64 | 检查 payload；表单超长会 413（16KB 上限），缩短内容 |
| 导出 `manifest.audit.valid=false` / `broken_at` 非空 | 审计链被篡改或截断/状态行缺失 | 这是**预期检测结果**：不要继续写入；用 `/api/v1/audit/verify` 定位 `broken_at`，从备份恢复；`audit_append_skipped=true` 表示状态行缺失导致未追加导出审计 |
| ZIP 解压后核对哈希失败 | 用了旧导出或手工改过文件 | 以 manifest 里的 sha256 重算；确认下载的是同 `export_no` 的包 |
| 移动端导出按钮被截断 | 旧 CSS | 确认 `app.css?v=10`；390px 下应为全宽单列 |

## 13. 已知限制

- 回放是**记录重放**：不重放 MQ 消息、不重放 Prometheus 原始样本、不还原当时的页面快照；只展示已落库的事件/审批/步骤/审计；
- 治理层按「事故存续窗口」归属冻结覆盖/清除审计（`incident_id` 为 NULL），若同窗口内有其他事故，这些记录会同时出现在各自治理层；这是启发式归属，已在说明区注明；
- `postmortem.updated`/`evidence.exported` 会同时出现在治理层与审计层（不同视角，非重复）；
- 导出记录仅在库内保留最近 10 条展示（页面）；`evidence_exports` 表本身不清理；无对象存储/下载历史文件，JSON/ZIP 每次即时生成；
- 复盘 5 个字段不强制全填即可导出（缺项在 manifest/`missing_fields`/Markdown 中显式标记），不阻塞取证；
- `GET /evidence` 有副作用（写导出记录 + 审计）；不做幂等键去重，重复点击会生成多个 `export_no`（每个都是一次独立取证）；
- 复盘表单/导出仍无 CSRF token（与既有实现一致，留待后续安全加固）；`GET` 导出可被跨站诱导（需已登录会话），公开演示时建议限制来源/加 Nginx 限流；
- 时间仅 UTC + CST 固定 UTC+8；不支持其他时区/本地化；
- Markdown/证据包不含截图或附件；回放动画为基础逐步播放，不做时间轴缩放/拖拽；
- 云端已验收（2026-12-29，云上 `a3e0865`；见第 11 节与 [evidence/M5-cloud-acceptance.md](evidence/M5-cloud-acceptance.md)）。

## 14. 文件清单

| 路径 | 说明 |
| --- | --- |
| `app/services/replay.py` | 回放聚合（五层时间线、双时区、runs/audit/postmortem/exports） |
| `app/services/postmortem.py` | 复盘字段校验、缺失项、Markdown 8 节、保存与审计 |
| `app/services/evidence.py` | 证据包 7 文件、manifest/哈希、导出记录与审计追加 |
| `app/api/replay.py` | 回放/复盘/证据 4 个 API |
| `app/timeutil.py` | UTC/CST 工具（`CST = UTC+8`、`format_utc/format_cst`） |
| `app/main.py` | `/replay`、`/incidents/{id}/replay`、`POST /incidents/{id}/postmortem`、notice、审计标签、version 0.6.0 |
| `app/models.py` | `IncidentPostmortem`、`EvidenceExport` |
| `sql/005_m5_postmortem.sql` | 两张新表与索引/FK |
| `templates/replay.html`、`templates/replay_index.html` | 回放与复盘页、复盘台账 |
| `templates/console_base.html`、`incident.html`、`login.html`、`index.html`、`runbooks.html`、`_icons.html`、`base.html` | 导航/入口/文案/图标/资源版本 `?v=10` |
| `app/static/app.js` | `initReplay()` 播放器；`app.css` 追加回放/复盘/证据样式 |
| `tests/test_m5_replay.py` | 回放与复盘 13 个测试 |
| `tests/test_m2.py` | 迁移文件清单补 005 |
| `scripts/smoke_m5.py` | 10 步云端/本地冒烟（仅标准库） |
| `docs/evidence/ui/m5-*.png` | 11 张本地界面截图 |
| `docs/REPLAY-POSTMORTEM.md` | 本文档 |

## 15. 关联文档

- [README.md](../README.md)：全链路说明、部署与验收标准；
- [docs/EXECUTOR.md](EXECUTOR.md)、[docs/K3S-INSTALL.md](K3S-INSTALL.md)、[docs/evidence/M4-cloud-acceptance.md](evidence/M4-cloud-acceptance.md)：执行器与云端验收；
- [docs/RUNBOOK-APPROVAL.md](RUNBOOK-APPROVAL.md)：四眼审批、冻结窗口、break-glass；
- [docs/ALERT-ACTION.md](ALERT-ACTION.md)、[docs/AUTH-UI.md](AUTH-UI.md)：告警与登录界面；
- [README.md](../README.md)：能力总览、API、数据模型、部署与验收命令。
