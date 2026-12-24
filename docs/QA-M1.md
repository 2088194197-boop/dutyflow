# M1 / M1.5 复盘问答（2026-12-23）

> 用途：面试复盘与后续排障参照。内容来自 2026-12-23 真实云端部署（M1）与当天下午的登录/界面改造（M1.5）；不含密码、token、私钥、Cookie 值。
> 原始记录：[evidence/M1-notes.md](evidence/M1-notes.md)、[M1.5-AUTH-UI.md](M1.5-AUTH-UI.md)、[evidence/M1.5-cloud-acceptance.md](evidence/M1.5-cloud-acceptance.md)。

## A. 云主机与网络

### Q1. 下单配置看起来都对，为什么买完访问不了？

- **现象**：第一版 4C8G / 100G（¥194.84）的配置概要显示「您没有为实例分配公网IP地址」；下单页「开通 IPv4 端口/协议」只有 22 / 80 / 443，没有 8080。
- **原因**：ECS 下单页默认不勾「分配公网 IPv4 地址」；8080 需要买完在安全组手动加。
- **处理**：重新下单为 4C8G / 60G ESSD Entry / 5 Mbps 按使用流量（每月 20GB 免费流量），确认分配公网 IP、时长 1 个月、不开自动续费，¥180.84。公网 IP `47.106.37.90`，入口 `http://47.106.37.90:8080`。
- **复盘**：下单前确认三件事——公网 IPv4、8080 安全组、时长/续费。

### Q2. 安全组端口填 `8080:8080` 为什么报错？

- **现象**：新版安全组「访问目的」的端口 chip 填 `8080:8080`，提示 `8080:8080不是有效的端口范围`。
- **原因**：该输入框的取值范围写法是 `起始/结束`，不是 `起始:结束`。
- **处理**：删掉原来的 chip，改为 `8080/8080`、协议「自定义 TCP」、允许、优先级 1、来源 `0.0.0.0/0`，保存后从公网 curl 得到 200。
- **遗留**：系统默认还留着 RDP(3389) 对 `0.0.0.0/0` 和两条重复的 SSH(22)，应删除并只留一条、来源限制为当前公网 IP。

### Q3. 端口怎么暴露才算安全边界清楚？

- 只有 `nginx` 绑定 `0.0.0.0:8080`；MySQL 3306、Redis 6379、RabbitMQ 5672/15672 只绑 `127.0.0.1`；`app` 的 8000 只在 Compose 内网 `expose`，不发布到宿主机；
- M2 新增的 Prometheus 9090、Alertmanager 9093、`market-query-svc` 9102 同样只绑 `127.0.0.1`，安全组不放行；
- 验收时用 `docker compose ps` 核对端口列，而不是只相信 compose 文件。

## B. 镜像与 Docker

### Q4. 第一次 `docker compose up -d --build` 为什么全部拉取超时？

- **现象**：`docker.io/library/nginx:1.27-alpine` 报 `dial tcp 103.200.31.172:443: i/o timeout`，随后 `No such image: mysql:8.0 / redis:7-alpine / rabbitmq:3.13-management-alpine`。
- **原因**：ECS 到 Docker Hub 直连不通。
- **处理**：在 `/etc/docker/daemon.json` 配置阿里云 ACR 个人版专属加速地址（`https://<id>.mirror.aliyuncs.com`），`systemctl daemon-reload && systemctl restart docker`，用 `docker info | grep -A2 'Registry Mirrors'` 确认；先 `docker pull mysql:8.0` 成功。

### Q5. 为什么 `mysql:8.0` 拉下来了，另外三个仍报 `not found`？

- **现象**：`failed to resolve reference "docker.io/library/rabbitmq:3.13-management-alpine": ... not found`；核对 Docker Hub 上这些 tag 都存在。
- **原因**：ACR 镜像加速器自 2024-07-02 起只对限定范围内的镜像生效，不是通用代理。
- **处理**：保留 ACR，追加 `https://docker.m.daocloud.io`、`https://docker.1ms.run`，重启 Docker；逐个 `docker pull` 四个镜像，再 `docker compose up -d --build`，5 个服务全部 healthy。M2 拉 `prom/prometheus:v2.55.1`、`prom/alertmanager:v0.27.0` 时沿用同一套路（失败时 `docker pull docker.m.daocloud.io/... && docker tag ...` 兜底）。
- **复盘**：不要把 4 个镜像的失败混在一起排查；逐个 pull 才能定位到「哪个源覆盖哪些镜像」。

### Q6. app 重建后为什么 502？

- **现象**：M1.5 重建 app 后，控制台返回 502。
- **原因**：`deploy/nginx/dutyflow.conf` 的 `upstream dutyflow_app { server app:8000; }` 是 Nginx 启动时解析 DNS；app 容器重建后 IP 变了，Nginx 还握着旧 IP。
- **处理**：`docker compose restart nginx` 重新解析；写进 M1.5/M2 部署步骤（提交 `be53fa0`）。

## C. Git 与上线

### Q7. `git push` 为什么报 `Invalid username or token`，而且地址跑到 gh-proxy.com？

- **现象**：`remote: Invalid username or token. Password authentication is not supported for Git operations.`；报错地址是 `https://gh-proxy.com/https://github.com/2088194197-boop/dutyflow.git/`。
- **原因**：① 本机全局 git 配置有 `url.https://gh-proxy.com/https://github.com/.insteadof=https://github.com/`，HTTPS 请求被改写走代理；② GitHub 已禁用密码推送，网页邮箱登录不是 Git 凭据。
- **临时处理**：`git bundle create D:\dsh\dutyflow.bundle --all`（62 objects，约 59KB）+ `scp` 到 `/opt/`，云上 `git clone dutyflow.bundle dutyflow` 上线 M1。

### Q8. 后来怎么修好 GitHub 推送？

- 本机生成专用无口令 ed25519 key：`C:\Users\Lenovo\.ssh\id_ed25519_dutyflow`；
- 公钥加到 GitHub → Settings → SSH and GPG keys（Title `dutyflow-local`，Authentication Key）；
- `origin` 改为 `ssh://git@ssh.github.com:443/2088194197-boop/dutyflow.git`（SSH over 443，绕开 HTTPS 重写与端口限制），并在仓库级 `core.sshCommand` 指定该私钥 + `IdentitiesOnly=yes`；
- 中间又卡了一次 `Permission denied (publickey)`：key 生成了但公钥还没加到 GitHub；加好后 `git ls-remote` 成功、`git push -u origin main` 成功；
- 现在仓库 `https://github.com/2088194197-boop/dutyflow` 公开，云上可直接 `git fetch https://github.com/2088194197-boop/dutyflow.git main`，bundle 只作兜底。

## D. 登录与界面（M1.5）

### Q9. 密码哈希为什么从 `$` 分隔改成 `:` 分隔？

- **隐患**：PBKDF2 常见写法 `pbkdf2_sha256$600000$<salt>$<hash>` 带 `$`；Docker Compose 读取 `.env` / environment 时会对 `$` 做变量展开，哈希会被截断或替换，导致登录永远失败。
- **处理**：改为 `pbkdf2_sha256:<iter>:<salt_b64>:<hash_b64>`（base64url、无 `=` 填充），对 env/shell 安全；哈希只写 `.env`，明文只在聊天里交付、不进仓库/文档/命令历史；`scripts/set_admin_password.py` 负责生成与写入（PBKDF2-HMAC-SHA256，600k 轮，16B 随机 salt）。

### Q10. 为什么用 Redis 服务端会话，而不是签名 Cookie？

- 需求是「单用户、登出即失效、改密后旧会话全部失效」：Cookie 只放 32B 随机 sid；Redis 存 `dutyflow:session:<sid>` = `[username, 密码指纹]`，TTL 12h（`SESSION_TTL_SECONDS=43200`）；
- 登出删除 key，旧 Cookie 立即重放无效；改密后密码指纹变化，旧会话自动失效；
- Redis 故障 **fail closed**：读不到会话按未登录处理（页面 303 / API 401），写不进会话时登录返回 503，不静默放行；
- Cookie `dutyflow_session`：`HttpOnly`、`SameSite=Lax`、`Path=/`；当前 HTTP 下 `COOKIE_SECURE=false`，上 HTTPS 后改 `true`；
- 本地预览/测试用 `SESSION_BACKEND=memory`，语义与 Redis 实现一致。

### Q11. 加了登录，原来的验收怎么保证不坏？

- `/healthz`、`/readyz`、webhook 鉴权、Redis 去重、审计链逻辑都没改；
- 变化点：控制台页面、`/api/v1/incidents*`、`/api/v1/audit/verify` 需登录（最后一项从公开改为登录后可见）；
- `scripts/smoke_m1.py` 从 7 步扩为 10 步：匿名拦截（页面 303 / API 401）、错密码 401 无 Cookie、登录 303 + HttpOnly、登出后旧 Cookie 重放被拦；密码通过 `DUTYFLOW_ADMIN_PASSWORD` 环境变量传入，不落盘；
- `pytest` 6 → 15 例：`test_m1.py` 改为登录态，新增 `test_auth.py` 9 例；审计条数断言计入 `auth.login`/`auth.logout`；篡改用例改为定位 `incident.created` 条目；
- 云上实测 10/10、`M1 SMOKE PASSED`；公网复核：匿名 `/` → 303 `/login`、`/incidents/1` → 303 `/login?next=...`、两个 API 401、登录后 200、登出后旧 Cookie 页面 303 / API 401、审计链 valid。

### Q12. 未登录访问不存在的路径，为什么不是 404 而是跳登录？

中间件先判会话再进路由：未登录访问任何非公开路径 → 303 `/login?next=...`，避免匿名探测路径是否存在；登录后不存在的页面才渲染 404 页（`/api/*` 仍是 JSON 404）。`/healthz`、`/readyz`、`/login`、`/logout`、`/static/*`、`/favicon.ico`、`/docs`、`/api/v1/webhooks/*` 公开放行。

### Q13. 界面返工了哪些地方？为什么会这样？

- **桌面全页截图侧栏只到 1000px**：sticky 侧栏只有 100vh；给 `.app-shell` 加左侧 236px 深色渐变，整页延伸到页底；
- **手机事故表被横向裁切、审计表把 `system:alertmanager` 逐字折行**：≤760px 把事故行改成 2 列卡片、审计表改成「字段名 + 值」卡片；390px 下 `scrollWidth == clientWidth == 390`、表格容器 `sw == cw == 360`；
- **手机出现双品牌 / 双登出**：980px 以下隐藏 topbar 的品牌、用户与登出，只留深色 rail 顶条（头像 + 登出）+ 浅色面包屑条；
- **移动端事故卡底部多出箭头**：`.ledger-row td { display:block }`（0,3,1）盖过 `.cell-go { display:none }`（0,3,0），改为 `.ledger-row .cell-go`（0,4,0）；
- **改完样式不生效**：静态资源 `max-age=3600` 且 URL 仍是 `?v=2`，Edge 用了缓存；版本 bump 到 `?v=3` 才生效，证据图重新截；
- **教训**：截图验证前先确认资源版本；CSS 优先级冲突用提高选择器解决，而不是堆 `!important`。

### Q14. 本机没有 Docker daemon，怎么开发和验证？

- 本机 Docker Desktop 未启动（npipe 不存在），所以本地验证不依赖 Docker：`.venv` + SQLite（`DATABASE_URL=sqlite:///./dev.db`）+ `SESSION_BACKEND=memory` + `DEDUPE_BACKEND=memory` + `MESSAGING_BACKEND=memory`，uvicorn 跑 `127.0.0.1:8000`；
- 依赖安装：`pip` 在前台超时/挂起，改用 `uv pip install --python .venv\Scripts\python.exe -r requirements-dev.txt`；
- 浏览器验证：Node 24 + Edge 159 headless，原生 WebSocket 连 CDP（`.preview/capture.mjs`，不入库），采集标题、统计、筛选、登录、复制、行点击、移动端溢出、console 报错并截图；空状态用独立空库 + 8001 端口验证；
- 因此 Compose 的第一次真实运行发生在云上——以云上验收证据为准，本地只证明应用逻辑与界面；
- 其他本地小坑：`python3` 别名损坏、Windows/WSL 的 8080 被占且 WSL localhost 与 Windows 不互通 → 固定 8000 预览；`dev.db` 曾变成 0 字节导致 `no such table: audit_logs`，重跑 `scripts/init_db.py` 恢复。

## 面试时怎么讲（30 秒版）

1. **一条真实故障链**：ECS 无公网 IP → 安全组端口语法 → Docker Hub 超时 → ACR 只覆盖限定镜像 → 多源 + 逐镜像拉取；核心是分层定位、不要把多个失败混在一起。
2. **一次安全边界设计**：只暴露 Nginx 8080、中间件只绑回环；服务端会话（登出/改密即失效、Redis 故障 fail closed）；PBKDF2 600k；严格 CSP、无内联脚本。
3. **一次可验证的交付**：审计链逐条哈希校验 + 10 步 smoke + 无头浏览器回归 + 云端证据归档；每次改动都有 commit 与验收记录。
