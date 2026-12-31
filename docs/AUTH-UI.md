# 登录与界面｜单用户登录与值班台界面重做

> 完成日期：2026-12-23（本地实现、测试与浏览器验收完成；同日已在云主机更新并验收，结果见 [evidence/M1.5-cloud-acceptance.md](evidence/M1.5-cloud-acceptance.md) 与第 6.7 节）
> 对应需求：控制台登录鉴权 + 登录页/控制台/详情页视觉与交互重做

## 1. 交付摘要

- **登录系统**：只允许一个值班账号 `opsadmin` 登录；无注册、找回密码、多用户切换。
- **鉴权范围**：未登录访问 `/`、`/incidents/{id}` 等页面会 303 跳转到 `/login?next=...`；未登录调用 `/api/v1/incidents*`、`/api/v1/audit/verify` 返回 `401`；`/healthz`、`/readyz`、`/api/v1/webhooks/alertmanager`、`/static/*` 保持公开。
- **会话保持**：随机 32 字节会话 ID 写入 `HttpOnly; SameSite=Lax; Path=/` Cookie（`dutyflow_session`），服务端会话存 Redis（本机预览用 memory 实现），默认 12 小时；刷新不掉线，登出/改密立即失效。
- **审计**：登录、登出分别写入审计链 `auth.login` / `auth.logout`（`incident_id = NULL`、actor=`user:opsadmin`、payload 含 username / ip / user_agent）；事故建单等原有审计不变。
- **界面重做**：登录页、事故值班台、事故详情页、404 页、移动端全部重做，统一为「Ops Ledger 值班账本」设计语言（深墨绿侧栏 + 暖石纸面 + 铜色强调 + 等宽数字 + 发丝线），无外链字体/CDN/图片，全部内联 SVG 与本地静态资源。
- **不引入新依赖**：密码哈希用标准库 `hashlib.pbkdf2_hmac` / `hmac` / `secrets`；不引入 python-multipart、itsdangerous、passlib、前端框架或构建工具。

## 2. 账号与凭据（写在哪、怎么改）

| 项目 | 值 / 位置 |
| --- | --- |
| 账号 | `opsadmin` |
| 明文密码 | **只在交付聊天消息中给出，不写入仓库、文档或脚本**；请自行存进密码管理器 |
| 密码哈希（云端） | 云主机 `/opt/dutyflow/.env` 的 `ADMIN_PASSWORD_HASH`（同时有 `ADMIN_USERNAME=opsadmin`） |
| 密码哈希（本机） | `D:\dsh\dutyflow\.env`（已被 `.gitignore` 忽略，仅本机预览用） |
| 生成/重置脚本 | `scripts/set_admin_password.py` |

哈希格式：`pbkdf2_sha256:<iterations>:<salt_b64url>:<hash_b64url>`，默认 600,000 次迭代、16 字节随机盐、32 字节派生密钥；分隔符用 `:` 而不是 `$`，避免被 Compose / shell 当作变量展开。哈希不是明文密码，但也不要公开 `.env`。

**查看当前配置（不打印明文）**：

```bash
# 云主机 /opt/dutyflow
grep -E '^(ADMIN_USERNAME|SESSION_BACKEND|COOKIE_SECURE)=' .env
grep -c '^ADMIN_PASSWORD_HASH=pbkdf2_sha256:' .env   # 应输出 1
```

**修改密码 / 重置**：

```bash
cd /opt/dutyflow
# 交互输入新密码（不回显、不落 shell 历史）
python3 scripts/set_admin_password.py --username opsadmin --write-env
# 或让脚本生成一个 20 位强密码（会打印一次，注意保存）
python3 scripts/set_admin_password.py --username opsadmin --generate --write-env
# 让新哈希生效（只重建 app；数据卷不动；随后重启 Nginx 重新解析 app 地址）
docker compose up -d --force-recreate app
docker compose restart nginx
```

改密后，旧会话因 `password_fingerprint` 变化立即失效，需要重新登录。

## 3. 鉴权设计

### 3.1 组件与数据流

```text
浏览器 ──POST /login（账号+密码）──▶ Nginx :8080 ──▶ FastAPI
                                                     │  PBKDF2 校验密码
                                                     │  生成随机 sid（32B）
                                                     ├─▶ Redis: dutyflow:session:<sid> = [username, password_fp]，TTL 12h
                                                     │  追加审计 auth.login
                                                     ▼
                                        Set-Cookie: dutyflow_session=<sid>; HttpOnly; SameSite=Lax; Path=/

后续请求 ──Cookie──▶ 中间件 _resolve_session ──▶ Redis GET ──▶ 比对 username + password_fp ──▶ request.state.user
未登录：页面 303 → /login?next=...；/api/* 返回 401 JSON
```

- 会话状态在服务端（Redis），Cookie 里只有随机 ID，不含用户名/权限/签名密钥；登出即删除 Redis key，旧 Cookie 重放无效。
- Redis 读异常时 **fail closed**：已登录请求按未登录处理；Redis 写异常时登录返回 503，不会静默放行。
- 本机预览用 `SESSION_BACKEND=memory`（进程内字典 + 过期时间），语义与 Redis 实现一致；云端默认 `redis`。
- 密码校验使用 `hmac.compare_digest`；账号不存在时也执行一次等价开销的哈希校验，并统一返回「账号或密码不正确，请重新输入。」
- `next` 参数只接受站内路径：拒绝 `https://…`、`//…`、反斜杠、控制字符、`/login`、`/logout`，否则回到 `/`；保留 path + query（如 `/incidents/7?tab=audit`）。
- 登录表单只接受 `application/x-www-form-urlencoded`，请求体上限 16 KB（超过返回 413）；不引入 `python-multipart`。

### 3.2 路由公开/保护矩阵

| 路径 | 未登录 | 登录后 |
| --- | --- | --- |
| `GET /login` | 200 登录页 | 303 → `safe_next(next)`（默认 `/`） |
| `POST /login` | 校验，成功 303 + Set-Cookie；失败 401 保留用户名 | — |
| `GET /logout` | 303 → `/login` | 删除 Redis 会话 + 审计 `auth.logout` + 清 Cookie → 303 `/login` |
| `GET /`、`/incidents/{id}` | 303 → `/login?next=...` | 200 控制台 / 详情页 |
| `GET /api/v1/incidents`、`/api/v1/incidents/{id}` | 401 JSON `{"detail":"authentication required"}` | 200 |
| `GET /api/v1/audit/verify` | 401 JSON（**登录与界面起由公开改为需登录**） | 200 |
| `POST /api/v1/webhooks/alertmanager` | 公开（仍用 `Authorization: Bearer <WEBHOOK_TOKEN>`） | 公开 |
| `GET /healthz`、`GET /readyz` | 公开（沿用原验收） | 公开 |
| `GET /static/*`、`/favicon.ico` | 公开（静态资源缓存 1 小时；`/favicon.ico` 307 到 `/static/favicon.svg`） | 公开 |
| `GET /docs`、`/redoc`、`/openapi.json` | 公开（Swagger 页面；实际 API 仍受保护） | 公开 |
| 不存在的路径 | 未登录先 303 到登录页；登录后渲染 HTML 404（`/api/*` 仍返回 JSON 404） | 404 页 |

### 3.3 对原有验收的影响与处理

- `/healthz`、`/readyz`、webhook、MySQL/Redis 去重、审计链逻辑**未改**，原验收项全部保留。
- `/api/v1/incidents*` 与 `/api/v1/audit/verify` 从匿名可读改为需登录（这是本次需求的应有变化）；`/api/v1/audit/verify` 的公开访问被移除，控制台里的「查看整链校验 JSON」在登录态下打开。
- `scripts/smoke_m1.py` 从 7 步扩为 **10 步**，仍以 `SMOKE PASSED` 收尾：在原有检查之外新增匿名拦截（页面 303 / API 401）、错误密码 401、登录、登出后旧 Cookie 重放被拦。脚本通过环境变量 `DUTYFLOW_ADMIN_PASSWORD` 接收密码（不落盘）；`.env` 里只读 `WEBHOOK_TOKEN` 与 `ADMIN_USERNAME`。
- `pytest` 从 6 例扩为 **15 例**（`tests/test_m1.py` 6 例改写为登录态 + `tests/test_auth.py` 9 例）；事故相关审计断言计入登录记录（如 `entries == 2` = 登录 + 建档），篡改用例改为定位 `incident.created` 条目。

### 3.4 安全响应头与 CSP

- `Content-Security-Policy`：`default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; img-src 'self' data:; style-src 'self'; script-src 'self'; font-src 'self'; connect-src 'self'`（`/docs`、`/redoc` 不加 CSP，避免 Swagger UI 资源被拦）。
- `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: same-origin`、`Permissions-Policy: camera=(), microphone=(), geolocation=()`。
- 控制台/登录页响应 `Cache-Control: no-store`；静态资源 `public, max-age=3600`。
- 模板中没有内联 `style=`、`<script>`、`onclick=`；所有样式在 `/static/app.css`，行为在 `/static/app.js`。

## 4. 界面重做

### 4.1 设计语言（Ops Ledger）

- **隐喻**：值班台是一本「事故账本」——编号、存证条数、哈希链、凭证式排版，而不是通用 SaaS 仪表盘。
- **配色**：深墨绿侧栏（`#10211b → #0a1612`）、暖石纸底（`#f4f0e8 → #eee9de`）、纸面卡片（`#fbf9f4`）、铜色强调（`#b4652f / #d79a6a`）、发丝线（`#ded8cb`）；语义色：严重红、警告琥珀、恢复绿、待处置铜、处理中蓝。
- **字体**：系统无衬线（PingFang SC / Microsoft YaHei / Segoe UI），等宽用于编号/时间/哈希（JetBrains Mono / Cascadia Mono / Consolas 回退），衬线斜体只用于登录页主标语点缀；**不加载任何外部字体**。
- **版式**：左侧 236px 固定品牌与导航 + 右侧内容列；顶部 56px 毛玻璃状态栏；卡片小圆角 6–10px + 发丝线 + 极浅纸纹渐变；页面最大宽度 1280px。
- **细节**：小号大写等宽 eyebrow、章节序号 01–04、圆点状态标签、点线引导的服务分布、账本页码 `#0001`、时间线节点、哈希截断 + tooltip、空状态命令卡、`prefers-reduced-motion` 降级、`:focus-visible` 铜色描边。

### 4.2 页面与交互

| 页面 | 要点 |
| --- | --- |
| 登录页 `/login` | 左侧深墨绿品牌栏：serif 标语「告警会重复，证据不会。」+ ALERT/INCIDENT/EVIDENCE 三行账本 + 创世哈希；右侧纸面登录卡：账号/密码（可显隐）、错误提示保留用户名、`next` 提示、安全说明三条；移动端隐藏左栏、顶部显示品牌 |
| 值班台 `/` | 标题区（日期、值班中状态）+ 四格统计（全部/待处置/处理中/已恢复）+ 事故记录账本（状态筛选、行点击、箭头、空状态命令卡与复制）+ 审计链面板（校验徽章、CHAIN TIP、最近 6 条、整链 JSON 链接）+ 服务分布 + 值班备忘；15 秒轮询 API 快照，发现变化才刷新 |
| 事故详情 `/incidents/{id}` | 编号/严重级别/状态标签 + 标题 + 元信息条 + LIFECYCLE 时长卡；左栏：告警明细（原始 labels/annotations/指纹/时间/generator）、审计链存证（prev/entry hash + 校验徽章 + CHAIN TIP）；右栏：处置时间线、档案字段、存证说明；手动刷新按钮（不自动轮询） |
| 404 | 大号 `404` + 发丝线 + 请求路径 + 「返回值班台 / 查看审计链」，保留侧栏与登录态 |
| 移动端 ≤980 / ≤760 / ≤520 | 侧栏变顶部品牌条（头像 + 登出）+ 面包屑状态栏；事故账本与审计表在 ≤760 改为卡片式堆叠（无横向裁切/滚动）；统计 2×2；告警字段两列；无横向溢出 |

### 4.3 交互脚本（无依赖、CSP 合规）

- `app.js` 仅做渐进增强：密码显隐、事故状态筛选、行点击跳转（保留链接/新窗口）、空状态命令复制（安全上下文用 Clipboard API，HTTP 下回退 `execCommand`）、15 秒快照轮询与手动刷新，会话失效时跳登录页；禁用 JS 时登录、筛选链接（提交表单）与详情链接仍可用。
- 所有脚本/样式均本地静态文件，`?v=3` 控制缓存。

### 4.4 本地视觉验证（已执行）

使用 Edge 159 headless + CDP（`.preview/capture.mjs`、`.preview/empty.mjs`，仅本地验证脚本，不入库）在 1440×1000 与 390×844 两档实测：

- 登录页标题「值班员登录」、密码显隐 password→text→password、错误密码/空 next 行为正确；
- 控制台：1 条事故、2 个侧栏面板、审计徽章「校验通过」、同步文案「已同步 HH:MM:SS · 15s」；筛选「已恢复」→ 0 行 + 空筛选提示，回「全部」→ 1 行；
- 详情：报警卡片 1、时间线 2、审计表 1 条、同步文案「当前页 · 手动刷新」；
- `/no-such-page`：大号 404 + 返回控制台链接；`/logout` 后访问 `/` 被 303 回 `/login`；
- 移动端 390px：控制台与详情均 `scrollWidth == clientWidth == 390`，表格容器无横向溢出；
- 空状态（临时空库 8001 端口）：`NO INCIDENTS YET / 账本还是空的`、命令卡、真实鼠标点击复制后文案变「已复制」；
- 全程无 JS 异常、无 CSP 拦截；唯一 console 记录是故意访问 `/no-such-page` 产生的 404 网络日志。

截图见 [docs/evidence/ui/](evidence/ui/)：`login-desktop.png`、`console-desktop.png`、`incident-desktop.png`、`not-found-desktop.png`、`console-empty.png`、`login-mobile.png`、`console-mobile.png`、`incident-mobile.png`。

## 5. 本地验收记录

```powershell
cd D:\dsh\dutyflow
.\.venv\Scripts\python.exe -m pytest -q
# 15 passed, 1 warning（StarletteDeprecationWarning: httpx → httpx2，不影响）
```

本地预览（SQLite + memory 会话/去重；`D:\dsh\dutyflow\.env` 已配置）：

```powershell
.\.venv\Scripts\python.exe scripts\init_db.py
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 另开终端：
$env:BASE_URL='http://127.0.0.1:8000'
$env:DUTYFLOW_ADMIN_PASSWORD='<登录密码>'
.\.venv\Scripts\python.exe scripts\smoke_m1.py
# 10/10 通过，最终输出 SMOKE PASSED
```

## 6. 云主机更新与验收（已于 2026-12-23 执行并验收）

云主机：`root@47.106.37.90`，代码 `/opt/dutyflow`，当前公网 `http://47.106.37.90:8080`。

### 6.1 上传新代码

本机（PowerShell）已重新生成 `D:\dsh\dutyflow.bundle`（包含全部提交）：

```powershell
scp D:\dsh\dutyflow.bundle root@47.106.37.90:/opt/
```

云主机：

```bash
cd /opt/dutyflow
git status --short                 # 应为空；若有改动先看 git diff 再决定
git fetch /opt/dutyflow.bundle main
git merge --ff-only FETCH_HEAD
git log --oneline -3               # 顶部应为登录与界面阶段提交
```

若 `fetch` 报 bundle 相关错误，改用全新目录克隆再带 `.env` 迁移（不要覆盖现有 `.env`）：

```bash
cd /opt
git clone /opt/dutyflow.bundle dutyflow-new
cp /opt/dutyflow/.env /opt/dutyflow-new/.env
cd /opt/dutyflow-new && docker compose up -d --build
```

### 6.2 写入值班账号（不改其他密钥）

```bash
cd /opt/dutyflow
printf '%s' '<登录密码>' | python3 scripts/set_admin_password.py --password-stdin --username opsadmin --write-env
grep -E '^(ADMIN_USERNAME|ADMIN_PASSWORD_HASH)=' .env | sed 's/=.*/=<set>/'
# 预期：ADMIN_USERNAME=<set> / ADMIN_PASSWORD_HASH=<set>
# 可选：确认 .env 中 SESSION_BACKEND 未显式写成 memory（缺省即 redis）
grep -E '^SESSION_BACKEND=' .env || echo 'SESSION_BACKEND defaults to redis'
```

### 6.3 重建并启动

```bash
cd /opt/dutyflow
docker compose up -d --build
docker compose restart nginx   # app 容器重建后 IP 可能变化；Nginx upstream 在启动时解析，需重启以重新解析
docker compose ps
# 期望：mysql / redis / rabbitmq healthy，app Up，nginx Up（0.0.0.0:8080->80）
curl -sS http://127.0.0.1:8080/healthz
curl -sS http://127.0.0.1:8080/readyz        # database=ok, dedupe=ok, dedupe_backend=redis
```

> 旧镜像构建缓存不影响：`--build` 会重打 app 镜像；需重建 app 容器以载入新环境变量，`docker compose up -d --build` 会自动重建 app（若只改了 `.env` 而没改代码，则 `docker compose up -d --force-recreate app`，随后同样 `docker compose restart nginx`）。
>
> 注意：`deploy/nginx/dutyflow.conf` 的 `upstream dutyflow_app { server app:8000; }` 是启动时解析，app 容器重建后 Nginx 可能仍握着旧 IP 而返回 502；所以重建后执行 `docker compose restart nginx`（后续告警与通知可改成 Docker DNS resolver + 变量 `proxy_pass`，本次未动 Nginx 配置）。

### 6.4 跑冒烟（10 步）

```bash
cd /opt/dutyflow
DUTYFLOW_ADMIN_PASSWORD='<登录密码>' python3 scripts/smoke_m1.py
# 预期 10 步全部通过，末尾 SMOKE PASSED
```

### 6.5 浏览器验收（按顺序）

1. 未登录打开 `http://47.106.37.90:8080/` → 应跳到 `http://47.106.37.90:8080/login`；
2. 直接打开 `http://47.106.37.90:8080/incidents/1` → 应跳到 `/login?next=%2Fincidents%2F1`；登录后回到 `/incidents/1`；
3. 未登录调用 `http://47.106.37.90:8080/api/v1/incidents` → 返回 `401` JSON；`/healthz`、`/readyz` 仍 200；
4. 登录页输入错误密码 → 停留在登录页、提示「账号或密码不正确，请重新输入。」；
5. 用 `opsadmin` + 密码登录 → 进入新版值班台；刷新页面仍保持登录；
6. 点击事故行进详情；点「刷新本页」「查看整链校验 JSON」；查看审计链中新增 `auth.login` 记录；
7. 点右上角/侧栏登出 → 回到登录页；浏览器后退或重开 `/` 应再次被拦；
8. 确认原验收仍通过：`bash scripts/send_test_alert.sh` 连续两次 → 第一次 `accepted`、第二次 `duplicate`；控制台刷新可见去重；审计链校验通过。

### 6.6 归档证据（云主机执行后把文件回传本机）

```bash
cd /opt/dutyflow
mkdir -p docs/evidence
docker compose ps > docs/evidence/M1.5-compose-ps.txt
DUTYFLOW_ADMIN_PASSWORD='<登录密码>' python3 scripts/smoke_m1.py | tee docs/evidence/M1.5-smoke.txt
curl -sS http://127.0.0.1:8080/healthz | tee docs/evidence/M1.5-healthz.json
curl -sS http://127.0.0.1:8080/readyz | tee docs/evidence/M1.5-readyz.json
curl -sS -o /dev/null -w 'anon / -> %{http_code} -> %{redirect_url}\n' http://127.0.0.1:8080/
curl -sS -o /dev/null -w 'anon /incidents/1 -> %{http_code} -> %{redirect_url}\n' http://127.0.0.1:8080/incidents/1
curl -sS -o /dev/null -w 'anon /api/v1/incidents -> %{http_code}\n' http://127.0.0.1:8080/api/v1/incidents
docker compose logs --tail=100 app > docs/evidence/M1.5-app-log.txt
```

本机回传：

```powershell
scp 'root@47.106.37.90:/opt/dutyflow/docs/evidence/M1.5-*' 'D:\dsh\dutyflow\docs\evidence\'
```

再截两张图（可另存到 `docs/evidence/ui/`，如 `cloud-login.png`、`cloud-console.png`、`cloud-incident.png`）并发回。

### 6.7 云端验收结果（2026-12-23）

- 云主机已更新到 `be53fa0`；`smoke_m1.py` 10/10 通过（`SMOKE PASSED`）；5 个服务 healthy；`/healthz`、`/readyz`（`dedupe_backend=redis`）正常；
- 公网复核：匿名 `/` → `303 /login`、`/incidents/1` → `303 /login?next=%2Fincidents%2F1`、业务 API → `401`；正确登录后页面/API 正常；登出后旧 Cookie 重放被拒（页面 `303`、API `401`）；
- 云上真实浏览器（headless Edge，公网）：登录页、值班台（3 条事故）、详情、404、登出守卫、手机 390px 均通过；截图在 `docs/evidence/ui/cloud/`；
- 完整记录、证据清单与遗留事项见 [evidence/M1.5-cloud-acceptance.md](evidence/M1.5-cloud-acceptance.md)。

## 7. 回滚

若云上新版异常：

```bash
cd /opt/dutyflow
# 回退到首版提交（会回到无登录旧版；先记录新提交号便于再切回）
git log --oneline -5
git checkout 4fd6181 -- .        # 仅临时回退工作区（或 git reset --hard 4fd6181 前先确认无未提交改动）
docker compose up -d --build app
docker compose restart nginx
```
更稳妥：回滚前先打 tag 并推送（`git tag <name> && git push`）；回滚只动代码，不动 MySQL/Redis 数据卷；`auth.*` 审计记录会保留在链中，旧版控制台不展示「登录控制台」但校验仍通过（校验只看哈希链）。

## 8. 已知限制与后续

- 当前用 `http://47.106.37.90:8080`，Cookie 无 `Secure`（`COOKIE_SECURE=false`）；上 HTTPS 后改为 `COOKIE_SECURE=true`。
- 单用户演示态，**没有登录失败限速/锁定**；公网长期开放前建议在 Nginx 层加 `limit_req_zone` 或接入 WAF，并在审批与冻结做多角色/RBAC。
- `/docs`、`/redoc`、`/openapi.json` 目前公开（FastAPI 文档页；业务 API 仍受保护）；最终演示前可加开关关闭。
- 会话存 Redis：Redis 重启/清空后需重新登录（`session` 与会话状态都在内存/Redis）；`COOKIE_SECURE` 切换或改密后旧会话失效。
- 未做 CSRF token：登录表单与登出依赖 `SameSite=Lax` + 单用户模型；后续多角色/审批落地时再补 CSRF/二次确认。
- 审计链当时仍是单实例假设；后续在执行器阶段改为 `audit_chain_state` 行锁串行。
- GitHub 推送已改用专用 SSH key（`ssh.github.com:443`）；网络不稳时可用 `git bundle + scp` 兜底。

## 9. 本次改动文件

- 新增：`app/auth.py`、`app/sessions.py`、`app/static/{app.css,app.js,favicon.svg}`、`templates/{login.html,console_base.html,error.html}`、`scripts/set_admin_password.py`、`tests/test_auth.py`、本文件、`docs/evidence/ui/*.png`、`docs/evidence/ui/cloud/*.png`、`docs/evidence/M1.5-*`、`docs/evidence/M1.5-cloud-acceptance.md`
- 修改：`app/config.py`、`app/main.py`、`templates/{base.html,index.html,incident.html}`、`scripts/smoke_m1.py`、`tests/{conftest.py,test_m1.py}`、`docker-compose.yml`、`.env.example`、`.gitignore`、`README.md`、`README.md`
- 未改：`app/api/*`、`app/audit.py`、`app/models.py`、`sql/001_init.sql`、`app/services/*`、`app/dedupe.py`、`Dockerfile`、`deploy/nginx/dutyflow.conf`、`requirements*.txt`
