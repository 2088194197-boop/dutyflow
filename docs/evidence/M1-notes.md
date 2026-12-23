# M1 云端验收记录与踩坑笔记（2026-12-23）

> 记录真实环境、真实故障与处理过程；不包含 `.env`、密码、token、私钥。

## 1. 环境与时间线

| 项 | 实际值 |
| --- | --- |
| 云主机 | 阿里云 ECS 经济型 e，`ecs.e-c1m2.xlarge`（4 vCPU / 8 GiB），华南1（深圳） |
| 系统盘 / 带宽 | ESSD Entry 60 GiB；公网带宽 5 Mbps、按使用流量（每月 20GB 免费流量） |
| 系统 | Rocky Linux 9.8（`Python 3.9.25`、`git 2.52.1`） |
| Docker | Docker 29.10.2（build 57d3ebd），Docker Compose v5.8.1 |
| 公网入口 | `http://47.106.37.90:8080`（仅 Nginx 对外；MySQL / Redis / RabbitMQ 只绑 `127.0.0.1`） |
| 代码位置 | `/opt/dutyflow`（`main` 基于 `4fd6181`，通过 git bundle + scp 上线） |
| 费用 | 首月 ¥180.84（预算上限 ¥200）；到期 2027-01-23，未开自动续费 |

时间线（CST）：

- 10:16 实例创建；10:53 左右完成 Docker / Compose 安装；
- 10:55 前后安全组 `8080/8080` 保存成功；
- 11:04 `docker compose up -d --build` 成功：9/9（镜像构建、卷、网络、5 个容器）；
- 11:06 用户运行 `python3 scripts/smoke_m1.py`，创建事故 `INC-20261223-68FFB7`；
- 11:08 从公网做只读复核，结果见 `M1-external-check.md`。

## 2. 实际踩坑与处理

### 2.1 ECS 下单必须勾“分配公网 IPv4”

第一次配置（4C8G/100G，¥194.84）没有公网 IP，安全组向导也没有 8080 入口。重新选为 60G 系统盘 + 5M 按流量后总价 ¥180.84，并确认分配公网 IP、时长 1 个月、不自动续费。

### 2.2 安全组端口要写 `8080/8080`，不是 `8080:8080`

新版安全组控制台“访问目的”的端口 chip 输入 `8080:8080` 会提示 `8080:8080不是有效的端口范围`；改为 `8080/8080`、自定义 TCP、允许、优先级 1、来源 `0.0.0.0/0` 后保存成功。

当前安全组仍保留系统默认的 RDP(3389) 对公网开放，**待删除**（Linux 实例用不到）；SSH 22 有两条重复规则（优先级 1 和 100），后续只保留一条并限制来源 IP。

### 2.3 Docker Hub 直连超时 + ACR 加速器只覆盖限定镜像

- 首次 `docker compose up -d --build`：`nginx` 等镜像 `dial tcp 103.200.31.172:443: i/o timeout`，全部镜像拉取失败；
- 配置阿里云 ACR 镜像加速后，`docker pull mysql:8.0` 成功，但第二次 compose 时 `redis:7-alpine`、`nginx:1.27-alpine`、`rabbitmq:3.13-management-alpine` 报 `failed to resolve reference ... not found`；
- 核对 Docker Hub 上这些 tag 均存在；根因是 ACR 加速器自 2024-07-02 起只支持限定范围内镜像（见[官方公告](https://www.alibabacloud.com/help/zh/acr/product-overview/product-change-acr-mirror-accelerator-function-adjustment-announcement)）；
- 修复：在 `/etc/docker/daemon.json` 保留 ACR，追加 `https://docker.m.daocloud.io` 与 `https://docker.1ms.run`；重启 Docker，逐个 `docker pull`，再 `docker compose up -d --build`，成功拉起 5 个容器。

### 2.4 GitHub HTTPS push 失败，改走 bundle + scp，再改 SSH over 443

- 现象：`remote: Invalid username or token. Password authentication is not supported for Git operations.`，失败地址被重写为 `https://gh-proxy.com/https://github.com/...`；
- 原因：本机全局 Git 配置有 `url.https://gh-proxy.com/https://github.com/.insteadof=https://github.com/`，且 GitHub 已禁用密码推送（网页邮箱登录不等于 Git 凭据）；
- 临时方案：`git bundle create dutyflow.bundle --all` + `scp` 到 `/opt/`，云主机 `git clone dutyflow.bundle dutyflow` 上线；
- 长期方案：本地生成专用 ed25519 key `~/.ssh/id_ed25519_dutyflow`，把公钥加到 GitHub，`origin` 改为 `ssh://git@ssh.github.com:443/2088194197-boop/dutyflow.git`，仓库级 `core.sshCommand` 指定该 key；这样绕过 HTTPS 密码与 gh-proxy 重写（GitHub SSH 走 443 端口）。

### 2.5 端口暴露与安全边界

- `docker compose ps` 确认：只有 `nginx` 绑定 `0.0.0.0:8080`；MySQL 3306、Redis 6379、RabbitMQ 5672/15672 等均只绑 `127.0.0.1`；
- app 的 8000 只在 Compose 内网暴露，不直接发布到宿主机；
- M1 控制台**没有登录鉴权**（当时为演示态）；2026-12-23 13:50 左右 M1.5 上线后已加单用户登录 + Redis 服务端会话 + 登录/登出审计（见 [M1.5-AUTH-UI.md](../M1.5-AUTH-UI.md)、[M1.5-cloud-acceptance.md](M1.5-cloud-acceptance.md)）；M3 再补多角色 RBAC/CSRF 与登录限速。

## 3. 验收证据清单

- [x] `M1-external-check.md` + `M1-external/`：公网只读复核（healthz / readyz / incidents / audit verify / 页面）；
- [x] M1 行为已由 M1.5 的 10 步 smoke 覆盖（`M1.5-smoke.txt`）；M1 旧版 7 步原始输出未单独归档；
- [x] 5 个服务状态见 `M1.5-compose-ps.txt`（同 5 服务；app/nginx 已重建）；
- [x] 旧版界面截图未单存；新版云上截图见 `ui/cloud/cloud-console-desktop.png`、`cloud-incident-desktop.png`；
- [x] 公网审计验链记录与 `M1.5-app-log.txt` 已归档；详见 `M1.5-cloud-acceptance.md`；
- [ ] GitHub 推送成功（待添加 SSH 公钥后执行）。

## 4. 复盘：如果重来一次

1. 买 ECS 前先确认“公网 IPv4 + 安全组 8080”两项，避免返工；
2. 国内 ECS 直接配“ACR + DaoCloud + 1ms”三源，并先逐个 `docker pull`，不要把 4 个镜像的失败混在一起排查；
3. GitHub 从一开始就用 SSH over 443（或 PAT），不要依赖本机 gh-proxy 的 HTTPS 重写；
4. 安全组只放行 22 + 8080，不要保留 RDP 3389；SSH 后续限制来源 IP。
