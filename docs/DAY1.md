# Day 1（2026-12-23）：把首版在云主机上跑起来

> 今天只做一件事：**在阿里云新主机上用 Docker Compose 启动 DutyFlow 首版，并通过端到端验收。**
> 不碰 K8s 执行器、不接真实告警、不买域名、不做 告警与通知；先拿到「第一次真实云上跑通」的确定性。
> 预计 2–3 小时（上午 1h：采购 + Docker；下午 1–2h：部署 + 验收 + 截图）。卡住 20 分钟就回传报错。
>
> **本次实际执行记录（2026-12-23）**：已在本指南的云主机上完成首版云端验收；实际配置、踩坑与公网复核见 [evidence/M1-notes.md](evidence/M1-notes.md)、[evidence/M1-external-check.md](evidence/M1-external-check.md)。后续按 [README.md](../README.md) 的「快速开始」继续。

## 0. 开始前先确认

- 预算：云主机按 **100 元/月左右**，上限 **200 元/月**；只买 1 台，月付 1 个月，不买 ACK / RDS / 云 Redis / Kafka / 域名 / CDN。
- 配置目标：**4C8G、系统盘 60–100G、带宽 3–5M、公网 IP**；系统 **Rocky 9 或 Ubuntu 22.04**。
  - 优先看「轻量应用服务器 4C8G」；若价格超过约 150 元/月，改 2C4G（首版–审批与冻结够用，执行器再升配或缩组件）。
  - 下单前把**配置 + 价格 + 时长**截图发我确认；不要发密码、私钥、验证码、支付信息。
- **不要**在云主机上安装 K8s/k3s、Docker Desktop、宝塔；今天只要 Docker + Compose。
- 安全组/防火墙只放行 **22、8080**；**永远不要**放行 3306 / 6379 / 5672 / 15672 / 6443。
- 本项目只用合成演示数据，不接实习单位网络、不使用任何真实客户/券商数据。

## 1. 买云主机（约 15–30 分钟）

### 1.1 下单选项

| 选项 | 选择 |
| --- | --- |
| 产品 | 阿里云 **轻量应用服务器** 或 **ECS 经济型 e 实例** 均可（轻量更省心；ECS 注意选「分配公网 IPv4」） |
| 地域 | 离你近的（华东/华北），演示延迟低即可 |
| 规格 | 4 vCPU / 8 GiB（预算紧可 2C4G，但要接受执行器更紧） |
| 系统盘 | 60–100 GiB（40G 也能跑 首版，但镜像/日志/K8s 会紧） |
| 带宽 | 3–5 Mbps；演示期推荐「按使用流量 + 峰值 5 Mbps」（拉镜像是入方向不计费，页面访问出方向流量很小，账单更省）；想账单固定就选「按固定带宽 3M」 |
| 操作系统 | **Rocky Linux 9** 或 **Ubuntu 22.04**（下面分别给命令；推荐 Rocky 9 与你本地一致） |
| 时长 | 1 个月，月付；记下到期日；先不开自动续费 |
| 登录方式 | root 密码（存密码管理器）或 SSH 密钥；推荐密码 + 只允许自己登录，后续再换密钥 |

### 1.2 网络放行

- **轻量应用服务器**：控制台 → 防火墙 → 添加规则：TCP 22（来源可先 `0.0.0.0/0`，后续建议限自己 IP）、TCP 8080（`0.0.0.0/0`）。
- **ECS**：下单页的「开通 IPv4 端口/协议」只有 22 / 80 / 443，**没有 8080**。下单时只勾 **SSH 22**（HTTP 80 可取消，ICMP 可留）；买完立刻进 ECS 控制台 → 实例 → 安全组 → 入方向 → 手动添加：协议 TCP、端口 **8080/8080**、授权对象 `0.0.0.0/0`。
- **公网 IP**：ECS 购买页务必勾选 **分配公网 IPv4 地址** 并选择带宽；配置概要里若显示「您没有为实例分配公网IP地址」就是没勾，买完无法直接访问。买完后 SSH 来源建议改成你自己的公网 IP（至少不要长期 22 对全网开放 + 弱密码）。
- 若页面要求「备案」才能开 80/443：今天不用 80/443，直接用 `http://<公网IP>:8080`，无需备案、无需域名。

### 1.3 登录并留一份环境快照

```bash
ssh root@<公网IP>          # 用户名以你创建实例时为准；非 root 在命令前加 sudo
cat /etc/os-release | head -3
nproc; free -h; df -h /
```

把上面三行输出发我（不含密码），我据此确认规格与系统。

## 2. 安装 Git + Docker + Compose（约 20–30 分钟）

### 2.1 Rocky Linux 9

```bash
sudo dnf -y install git dnf-plugins-core
sudo dnf config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
sudo dnf -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
docker --version && docker compose version
```

### 2.2 Ubuntu 22.04（二选一）

```bash
# 简单路径（若包存在）
sudo apt-get update
sudo apt-get install -y git docker.io docker-compose-v2
sudo systemctl enable --now docker
docker --version && docker compose version
```

如果 `docker-compose-v2` 安装失败，改用 Docker 官方源：

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg git
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
docker --version && docker compose version
```

### 2.3 拉取镜像慢/超时怎么办（本次实际踩坑，必看）

2026-12-23 实测：ECS 直连 Docker Hub 超时（`dial tcp 103.200.31.172:443: i/o timeout`）。只配阿里云 ACR 镜像加速器后，`mysql:8.0` 能拉，但 `redis:7-alpine`、`nginx:1.27-alpine`、`rabbitmq:3.13-management-alpine` 报 `not found`。

**原因**：ACR 镜像加速器自 2024-07-02 起只支持限定范围内的镜像，不再是 Docker Hub 的无差别代理；这次 `mysql` 在范围内，另外三个不在。不是 tag 写错（当天核对过这些 tag 在 Docker Hub 均存在），也不是 Compose 配置错。参考：[ACR 镜像加速器功能调整公告](https://www.alibabacloud.com/help/zh/acr/product-overview/product-change-acr-mirror-accelerator-function-adjustment-announcement)。

**解决**：保留 ACR，再追加两个公共回退源。在阿里云「容器镜像服务 ACR」控制台 → 镜像工具 → 镜像加速器拿到专属地址，写入 `/etc/docker/daemon.json`：

```bash
sudo tee /etc/docker/daemon.json >/dev/null <<'EOF'
{
  "registry-mirrors": [
    "https://<你的ACR加速地址>",
    "https://docker.m.daocloud.io",
    "https://docker.1ms.run"
  ]
}
EOF
sudo systemctl daemon-reload
sudo systemctl restart docker
docker info | grep -A4 'Registry Mirrors'
```

然后**逐个拉**，便于定位（不要一次性 compose）：

```bash
docker pull redis:7-alpine
docker pull nginx:1.27-alpine
docker pull rabbitmq:3.13-management-alpine
docker pull python:3.11-slim
docker compose up -d --build
```

- 若仍有个别镜像失败，可绕过官方镜像名，直接从 DaoCloud 拉并重新打 tag：

```bash
docker pull docker.m.daocloud.io/library/redis:7-alpine
docker tag docker.m.daocloud.io/library/redis:7-alpine redis:7-alpine
# nginx / rabbitmq / python 同理
```

- 仍失败就发 `docker pull <镜像>` 的完整报错 + `docker info | grep -A4 'Registry Mirrors'`；不要同时装多个 Docker 版本。
- ACR 专属地址不要写进公开仓库/公开群；它是账号级地址，不算密码，但没必要外传。

## 3. 把代码放到云主机（约 10 分钟）

本地仓库已初始化并提交（`D:\dsh\dutyflow`，分支 `main`）。二选一：

### 方案 A：GitHub（推荐，后续交付也用它）

1. 在 GitHub 新建一个**空仓库** `dutyflow`（不要勾 README / .gitignore / license，避免推送冲突；仓库不含密钥，可以 public；想先 private 也行，但云主机 clone 需要 PAT/SSH）。
2. 在 Windows 本地执行（把 `<你的用户名>` 换成你的 GitHub 用户名）：

```powershell
cd D:\dsh\dutyflow
git remote add origin https://github.com/<你的用户名>/dutyflow.git
git push -u origin main
```

3. 在云主机执行：

```bash
sudo mkdir -p /opt && cd /opt
git clone https://github.com/<你的用户名>/dutyflow.git
cd /opt/dutyflow
```

> 如果 push 时提示要登录：用 GitHub 用户名 + Personal Access Token（或已配置的 SSH key）；不要把 token 发给我。

### 方案 B：不走 GitHub，用 git bundle 传（离线兜底）

Windows 本地：

```powershell
cd D:\dsh\dutyflow
git bundle create ..\dutyflow.bundle --all
scp ..\dutyflow.bundle root@<公网IP>:/opt/
```

云主机：

```bash
cd /opt
git clone dutyflow.bundle dutyflow
cd /opt/dutyflow
```

验证代码到位：`ls` 应看到 `app/`、`docker-compose.yml`、`scripts/smoke_m1.py`、`docs/`。

## 4. 配置 `.env`（约 10 分钟）

```bash
cd /opt/dutyflow
cp .env.example .env
chmod 600 .env
openssl rand -hex 16   # 运行 4 次，生成 4 个随机值，分别填到下面 4 项
nano .env               # 没有 nano 就用 vi .env
```

至少改这 4 项（**只用字母数字/十六进制，不要带 `@ : / # ?` 等字符**）：

```dotenv
MYSQL_ROOT_PASSWORD=<第1个随机值>
MYSQL_PASSWORD=<第2个随机值>
RABBITMQ_PASSWORD=<第3个随机值>
WEBHOOK_TOKEN=<第4个随机值>
```

- `DATABASE_URL` / `REDIS_URL` / `RABBITMQ_URL` 保持示例即可：Compose 会按服务名覆盖 app 的环境变量。
- `DEDUPE_BACKEND=redis` 保持不变。
- 不要把 `.env` 内容、密码、token 发给我；回传日志前先确认没有打印它们。

## 5. 启动并验收（约 30–45 分钟）

### 5.1 启动

```bash
cd /opt/dutyflow
docker compose up -d --build
docker compose ps
```

- 首次会拉取 mysql/redis/rabbitmq/nginx 镜像并构建 app，可能需要几分钟；
- 等 `docker compose ps` 里 mysql/redis/rabbitmq/app/nginx 全部 `healthy`（mysql 首次初始化约 30–60 秒）；
- 看日志：`docker compose logs --tail=50 app`；按 `Ctrl+C` 退出日志。

### 5.2 基础检查

```bash
curl -sS http://127.0.0.1:8080/healthz; echo
curl -sS http://127.0.0.1:8080/readyz; echo
```

期望：`/healthz` 返回 ok；`/readyz` 中 `database`、`dedupe` 均为 `ok` 且 `dedupe_backend=redis`。

### 5.3 端到端验收脚本（核心）

```bash
python3 scripts/smoke_m1.py | tee docs/evidence/M1-smoke.txt
```

Rocky 9 自带 Python 3.9 即可运行（脚本已用 `from __future__ import annotations` 兼容 3.9）；若 `python3 --version` 低于 3.9 或没有 `python3`，在 app 容器内跑同一脚本（镜像已带 `scripts/` 和 token）：

```bash
docker compose exec -e BASE_URL=http://127.0.0.1:8000 app python scripts/smoke_m1.py | tee docs/evidence/M1-smoke.txt
```

看到 `SMOKE PASSED` 即通过。脚本会验证：healthz/readyz、首次 accepted、重复告警 duplicate 且同一事故、告警数=1、时间线、审计链、控制台页面、无 token 401。

### 5.4 手动复验重复告警（可选，演示用）

```bash
bash scripts/send_test_alert.sh
bash scripts/send_test_alert.sh   # 第二次应返回 duplicate: true，且 incident 与第一次相同
```

### 5.5 浏览器验收（Windows 上打开）

1. 打开 `http://<公网IP>:8080`：看到事故台列表，至少有一条 smoke 建的事故；
2. 点进事故详情：看到告警明细（1 条）、时间线（`incident_created`、`alert_received`）、审计链；
3. 打开 `http://<公网IP>:8080/api/v1/audit/verify`：`valid: true`；
4. 截图保存为：`docs/evidence/M1-console.png`、`docs/evidence/M1-detail.png`（提交到仓库，注意别截到密码/终端敏感信息）。

### 5.6 留存证据（云主机上执行）

```bash
cd /opt/dutyflow
mkdir -p docs/evidence
docker compose ps > docs/evidence/M1-compose-ps.txt
curl -sS http://127.0.0.1:8080/api/v1/audit/verify | tee docs/evidence/M1-audit-verify.json
docker compose logs --tail=100 app > docs/evidence/M1-app-log.txt
```

截图上传到本地 `D:\dsh\dutyflow\docs\evidence\`（或直接 scp 到云主机同目录），然后 `git add` / `commit` / `push`。

## 6. 完成后回传清单

发我这些（**不要发 `.env`、密码、私钥、token**）：

1. `cat /etc/os-release | head -3`、`nproc`、`free -h`、`df -h /` 的输出；
2. `docker compose ps` 的输出（5 个服务是否 healthy）；
3. `smoke_m1.py` 最后 10 行（是否 `SMOKE PASSED`）；
4. `curl -sS http://<公网IP>:8080/readyz` 的输出（确认 `dedupe_backend=redis`）；
5. 事故台/详情页两张截图；
6. 当前日期 + 你实际投入的时间；遇到过的坑（一句话即可）。

## 7. 排障速查（先看这里，再发我）

| 现象 | 先做什么 |
| --- | --- |
| 浏览器打不开 `http://<IP>:8080`，但 `curl 127.0.0.1:8080/healthz` 正常 | 云安全组/轻量防火墙没放行 8080；检查入方向规则 |
| `docker compose ps` 里 mysql 一直 unhealthy | `docker compose logs --tail=100 mysql`；确认 `.env` 密码无特殊字符；首次初始化需 30–60 秒 |
| app 起不来/502 | `docker compose logs --tail=100 app`；确认 mysql/redis/rabbitmq 已 healthy；`docker compose restart app` |
| 改了 `.env` 密码后 mysql 连不上 | 已初始化过的 mysql 卷不会重设密码；Day 1 可直接 `docker compose down -v` 清空卷重来（**会清数据**，确认没有要保留的事故） |
| `smoke_m1.py` 报 401 | 脚本读的是云主机 `.env` 的 `WEBHOOK_TOKEN`；确认 `.env` 中 `WEBHOOK_TOKEN` 与容器一致，改过就 `docker compose up -d` 重建 app |
| `smoke_m1.py` 报 duplicate 但不同事故 | 看 `docs/evidence/M1-compose-ps.txt` 与 app 日志；把完整输出发我 |
| 镜像拉取超时 | 按 2.3 配镜像加速；仍失败发 `docker pull mysql:8.0` 完整报错 |
| 磁盘快满 | `docker system df`、`df -h`；清理旧镜像/日志；至少留 10G |
| 8080 被占用 | 用 `ss -lntp` 查看占用 8080 的进程；云主机上一般不会；若被占，先确认是什么进程，不要乱杀 |

## 8. 今天明确不做

- 不装 K8s/k3s（后续执行器阶段再做）；不买 ACK/RDS/云 Redis；不买域名/证书；
- 不接真实 Prometheus/Alertmanager、不做 ack/resolve（后续告警阶段再做）；不做登录/审批（后续审批与冻结阶段再做）；
- 不把 3306 / 6379 / 5672 / 15672 暴露公网；不把 `.env` 提交 Git；
- 不因为「想一次到位」而改架构、加功能；今天只验收首版。

## 9. 时间盒与兜底

| 时间 | 目标 | 未完成怎么办 |
| --- | --- | --- |
| 上午 1h | 下单 + SSH + Docker/Compose 装好 | 若采购/安装卡住：下午继续，首版验收顺延到 12/24；不要跳过验收直接进入下一阶段 |
| 下午 1–2h | 拉代码 + `.env` + Compose + smoke + 截图 | 若镜像拉取慢：先配加速/重试；仍不行就记录报错，保留环境，第二天继续 |
| 晚上 10 分钟 | 证据入库 + 回传清单 | 至少提交 `M1-smoke.txt` 与 `M1-compose-ps.txt` |

## 10. 验收标准（Day 1 结束时应全部满足）

- [ ] 云主机 4C8G（或 2C4G）可 SSH，安全组只开 22/8080；
- [ ] `docker compose ps` 五个服务健康；
- [ ] `python3 scripts/smoke_m1.py` 输出 `SMOKE PASSED`；
- [ ] 浏览器打开公网地址能看到事故台与事故详情；
- [ ] `/readyz` 显示 `dedupe_backend=redis`；`/api/v1/audit/verify` 为 `valid: true`；
- [ ] `docs/evidence/` 至少包含 `M1-smoke.txt`、`M1-compose-ps.txt`、`M1-audit-verify.json`、两张截图；
- [ ] 代码/证据已 commit 并 push 到 GitHub（或 bundle 已更新）。

## 11. 后续路线

- 验收通过后回传第 6 节清单；后续按 [README.md](../README.md) 的「快速开始」继续接入真实 Prometheus/Alertmanager 告警、ack/resolve、审批与执行（阶段细节见 `docs/` 下各专题文档）；
- 如果今天有剩余时间：只做「把截图/证据提交、把遇到的问题记到 `docs/evidence/M1-notes.md`」，不做新功能；
- 任何一步报错：把**执行的命令 + 完整报错 + `docker compose ps`** 发我，20 分钟内解决不了就换方案，不硬耗。
