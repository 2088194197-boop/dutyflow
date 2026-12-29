# M4：k3s 部署与运维手册（K8s 部署包）

> 状态：部署包已完成并通过离线校验；云上实际部署与验收于 2026-12-28 完成（云上 `109ac6b`，`m4_k8s_prepare.sh` PASS=16 FAIL=0、`smoke_m4.py` 10/10），记录见 [evidence/M4-cloud-acceptance.md](evidence/M4-cloud-acceptance.md)，当天 E1–E11 故障复盘见 [M4-CLOUD-INCIDENT-REVIEW.md](M4-CLOUD-INCIDENT-REVIEW.md)。
> 适用范围：阿里云 ECS（Rocky Linux 9.8，4 vCPU / 8 GiB / 60 GiB，公网 `47.106.37.90`，私网 `10.0.2.1`，root SSH，代码在 `/opt/dutyflow`）。
> 关联文档：[M3 Runbook 与四眼审批](M3-RUNBOOK-APPROVAL.md) · [M2 告警与状态机](M2-ALERT-ACTION.md) · [路线图](ROADMAP.md)

## 1. 这一阶段交付了什么

M4 把 M3 的「审批通过 → 执行」链路落到真实基础设施上：**在现有 Compose 栈旁新增一个单节点 k3s**，用标准 k3s（containerd，不使用 `--docker`）+ 本地镜像导入的方式承载三类工作负载，Compose 的 9 个服务**不迁移、不重启**（除 mysql/redis 的端口绑定调整）。

| 交付物 | 用途 |
| --- | --- |
| `deploy/k8s/00-namespace.yaml` | Namespace `dutyflow` |
| `deploy/k8s/10-rbac.yaml` | 两个最小权限 SA：`dutyflow-executor`（执行器）与 `market-entry`（维护页 reloader） |
| `deploy/k8s/20-market-entry.yaml` | ConfigMap `market-entry-conf`（nginx 配置 + 维护页 + `mode`）、Deployment/Service `market-entry`（NodePort **30080**） |
| `deploy/k8s/30-market-query-svc.yaml` | Deployment/Service `market-query-svc`（NodePort **30002**，仅本机/集群内探测，不对外） |
| `deploy/k8s/40-executor.yaml` | Deployment `executor`（常驻 worker，读取 Secret `dutyflow-runtime`） |
| `scripts/m4_k3s_install.sh` | 一键安装/修复 k3s（国内镜像源、`registries.yaml`、Node Ready、airgap 回退） |
| `scripts/m4_k8s_prepare.sh` | 构建/导入镜像、生成 Secret、apply manifests、等 rollout、自检（HTTP + RBAC + 数据面） |
| `docs/M4-K3S-INSTALL.md` | 本手册 |

**同仓库配套交付**（已落盘，与本手册对齐）：`docker-compose.yml`（mysql/redis 端口绑定改为 `${DUTYFLOW_DATA_BIND:-127.0.0.1}:3306:3306` / `...:6379:6379`）、`.env.example` 的 `DUTYFLOW_DATA_BIND` / `EXECUTOR_*` / `K8S_*` / `NGINX_*`、`demo/` 的 `APP_VERSION`/`DEFAULT_LATENCY_MS`、`app/executors/` 与 4 个 runbooks、`sql/004_m4_executor.sql`、`scripts/smoke_m4.py` 与 `docs/M4-EXECUTOR.md`。

**明确不做**：不改安全组（不调用阿里云 API）、不迁移/重启 Compose 栈、不把 Secret 写进 git、不执行 `git commit/push`、不删除 Compose 数据卷。

## 2. 架构与组件

### 2.1 架构图

```text
              公网用户 / 浏览器
                    │  http://47.106.37.90:30080/   （安全组放行入方向 TCP 30080）
                    ▼
┌─────────────────────────── ECS 47.106.37.90 / 私网 10.0.2.1 ───────────────────────────┐
│                                                                                         │
│  k3s（containerd，单节点；namespace: dutyflow）                                          │
│  ┌─────────────────────────────────┐       ┌─────────────────────────────────┐          │
│  │ Deployment market-entry         │       │ Deployment market-query-svc     │          │
│  │  [nginx]  proxy_pass ───────────┼──────▶│  dutyflow-market-query-svc:local│          │
│  │  [reloader] 读 ConfigMap         │       │  :9102  /healthz /quote         │          │
│  │     └─ 写 mode.conf / html 目录  │       │  APP_VERSION / DEFAULT_LATENCY  │          │
│  │        （共享 emptyDir）         │       └───────────────┬─────────────────┘          │
│  │  SA: market-entry               │                       │ Service market-query-svc     │
│  └──────────────┬──────────────────┘                       │ :9102 / NodePort 30002       │
│                 │ Service market-entry :80 / NodePort 30080 │ （不对外）                   │
│  ┌──────────────▼──────────────────┐                       │                             │
│  │ Deployment executor (Recreate)  │─── Service DNS ───────┘                             │
│  │  SA: dutyflow-executor          │                                                      │
│  │  worker --loop                  │                                                      │
│  │  patch Deployment / ConfigMap   │                                                      │
│  └──────────────┬──────────────────┘                                                      │
│                 │ Secret dutyflow-runtime：DATABASE_URL / REDIS_URL                     │
└─────────────────┼───────────────────────────────────────────────────────────────────────┘
                  │ 10.0.2.1:3306 / 10.0.2.1:6379（私网 IP，仅 VPC 内可达）
┌─────────────────▼────────────────── 宿主机 Docker / Compose（不迁移）───────────────────┐
│ mysql(10.0.2.1:3306)  redis(10.0.2.1:6379)  rabbitmq  app(8000，仅 Compose 内网)  notifier │
│ nginx(0.0.0.0:8080，原入口)  prometheus  alertmanager  market-query-svc(127.0.0.1:9102)  │
└──────────────────────────────────────────────────────────────────────────────────────────┘
```

### 2.2 组件与端口

| 组件 | 位置 | 端口 | 是否对外 | 说明 |
| --- | --- | --- | --- | --- |
| `market-entry` nginx | k3s `dutyflow` | Service 80 / **NodePort 30080** | **是**（安全组放行 30080） | 行情服务统一入口；normal 反代 `market-query-svc:9102`，maintenance 返回 503 维护页 |
| `market-entry` reloader | k3s `dutyflow` | 无 | 否 | 监听 ConfigMap `market-entry-conf.mode`，写 `mode.conf`/`maintenance.html` 并 reload nginx；SA `market-entry` |
| `market-query-svc` | k3s `dutyflow` | Service 9102 / **NodePort 30002** | **否**（不要放行安全组） | 被演练的行情服务；`APP_VERSION=v1-good`、`DEFAULT_LATENCY_MS=0` 由 env 驱动 |
| `executor` | k3s `dutyflow` | 无 | 否 | 常驻 worker：轮询执行请求 → 调 K8s patch/rollout undo、改 ConfigMap、健康检查；SA `dutyflow-executor` |
| `dutyflow-runtime`（Secret） | k3s `dutyflow` | — | — | `DATABASE_URL`、`REDIS_URL` 指向 `10.0.2.1`；**只在集群内，不进 git** |
| Compose mysql | 宿主机 Docker | **10.0.2.1:3306** | 仅 VPC 私网 | 由 `DUTYFLOW_DATA_BIND=10.0.2.1` 控制；安全组不要放行 3306 |
| Compose redis | 宿主机 Docker | **10.0.2.1:6379** | 仅 VPC 私网 | 同上；executor 用作锁与执行队列后端 |
| Compose nginx | 宿主机 Docker | 0.0.0.0:8080 | 是（现状不变） | 原 DutyFlow 控制台入口，**不走 k3s** |
| Compose app / notifier / rabbitmq / prometheus / alertmanager | 宿主机 Docker | 仅 Compose 内网 / 现有绑定 | 现状不变 | M4 未迁移，保持原状 |

### 2.3 流量与执行链路

- **行情入口（normal）**：公网 `:30080` → k3s servicelb(klipper-lb) → `market-entry` nginx `:80` → `market-query-svc:9102`。`/nginx-health` 由 nginx 本地直接返回 `200 ok`，不经过 upstream。
- **维护页（maintenance）**：公网 `:30080` → nginx 命中 `return 503` + `error_page 503 /maintenance.html` → 返回内联 CSS 的维护页（「行情服务维护中，请稍后重试」）。`/nginx-health` 仍返回 200，因此 Pod 保持 Ready，不会误触发重启。
- **切换机制**：executor 根据执行请求 `patch` ConfigMap `market-entry-conf` 的 `mode`（`normal` ↔ `maintenance`）→ reloader 每 2s 读取 ConfigMap → 写 `/etc/nginx/conf.d/mode.conf` 与 `/usr/share/nginx/html/maintenance.html` → 通过共享进程命名空间 + `/run/nginx/nginx.pid` 给 nginx 发 reload 信号。
- **回滚**：executor 调 `kubectl rollout undo`（等价）把 `market-query-svc` 回滚到上一 revision；env 变更（`kubectl set env`）会生成新 revision，`revisionHistoryLimit: 10` 保留足够历史。
- **数据面**：executor Pod → `10.0.2.1:3306`（MySQL）、`10.0.2.1:6379`（Redis），由 Secret `dutyflow-runtime` 注入；`hostAliases` 预留 `app → 10.0.2.1`（当前 runbooks 不访问 `app:8000`，见 §16）。
- **镜像来源**：`dutyflow-app:local`、`dutyflow-market-query-svc:local`、`nginx:1.27-alpine` 全部由 `m4_k8s_prepare.sh` 在宿主机 `docker build/pull` 后 `docker save | k3s ctr images import -` 导入 k3s containerd；manifests 一律 `imagePullPolicy: Never`，运行时不访问 Docker Hub。

## 3. 前置条件与安全组

### 3.1 环境事实（执行前确认）

| 项 | 期望值 | 检查命令 |
| --- | --- | --- |
| 系统 | Rocky Linux 9.8 / root | `cat /etc/os-release`；`id -u` 为 0 |
| 资源 | 4 vCPU / 8 GiB / 60 GiB；`/var/lib` 可用 ≥ 5 GiB | `df -h /var/lib`；`free -h` |
| 网络 | 公网 `47.106.37.90`，私网 `10.0.2.1`；能访问 `rancher-mirror.rancher.cn` | `ip -4 addr`；`curl -fsSI https://rancher-mirror.rancher.cn/k3s/k3s-install.sh` |
| Docker | 29.x + Compose v5.x；`/etc/docker/daemon.json` 已有 registry-mirrors | `docker version`；`docker compose version`；`cat /etc/docker/daemon.json` |
| firewalld | inactive（不要新开） | `systemctl is-active firewalld` |
| 代码 | `/opt/dutyflow` 含 M4 代码（`app/executors/`、`deploy/k8s/`、`scripts/m4_*.sh`） | `ls deploy/k8s app/executors` |
| `.env` | 含 `MYSQL_PASSWORD`（与 Compose mysql 一致）与 `DUTYFLOW_DATA_BIND=10.0.2.1` | `grep -c '^DUTYFLOW_DATA_BIND=10.0.2.1$' .env`（**不要打印 `.env` 内容**） |
| Compose 数据面 | mysql 绑定 `10.0.2.1:3306`、redis 绑定 `10.0.2.1:6379` | `ss -lntp | grep -E ':3306|:6379'` → 应显示 `10.0.2.1` |
| 现有栈 | 9 个 Compose 服务运行正常 | `docker compose ps` |
| 安全组 | 已放行 22、8080、**30080**（2026-12-28 验收时已加，0.0.0.0/0）；**不要放行 30002/3306/6379/6443** | 阿里云控制台 → ECS → 安全组 → 入方向 |

### 3.2 部署前必须由 Lead 完成的两处改动

1. **`docker-compose.yml`**：mysql / redis 端口绑定改为
   ```yaml
   ports:
     - "${DUTYFLOW_DATA_BIND:-127.0.0.1}:3306:3306"
     - "${DUTYFLOW_DATA_BIND:-127.0.0.1}:6379:6379"
   ```
2. **云上 `/opt/dutyflow/.env`**：增加 `DUTYFLOW_DATA_BIND=10.0.2.1`（`.env` 不入库；本手册不写任何真实密码）。

生效方式（仅重建 mysql/redis 两个容器，数据卷保留；建议低峰执行）：

```bash
cd /opt/dutyflow
docker compose up -d mysql redis
# 确认不再只监听 127.0.0.1：应看到 10.0.2.1:3306 与 10.0.2.1:6379
ss -lntp | grep -E ':3306|:6379'
```

> 若 `ss` 仍显示 `127.0.0.1:3306`：`.env` 未生效或容器未重建。先 `docker compose config | grep -A2 DUTYFLOW_DATA_BIND` 确认渲染结果，再 `docker compose up -d --force-recreate mysql redis`。

### 3.3 安全组规则

| 方向 | 协议/端口 | 源 | 用途 | 是否必须 |
| --- | --- | --- | --- | --- |
| 入方向 | TCP 22 | 运维来源 IP | SSH | 现状 |
| 入方向 | TCP 8080 | 0.0.0.0/0 | 现有 Compose nginx 控制台 | 现状不变 |
| 入方向 | **TCP 30080** | **0.0.0.0/0** | **行情入口（market-entry NodePort）** | **M4 必须** |
| 入方向 | TCP 30002 | 不放行 | market-query-svc 仅本机/集群内探测 | **不要放行** |
| 入方向 | TCP 3306 / 6379 / 6443 | 不放行 | 数据面/API 仅私网或本机；executor 走 VPC 私网 `10.0.2.1` | **不要放行** |

脚本**不会**修改安全组；30080 需在阿里云控制台手工添加入方向规则（见步骤 2）。

## 4. 云上执行顺序（速查）

```bash
# 0) 前置（Lead）：/opt/dutyflow 代码更新到含 M4 的版本；.env 加 DUTYFLOW_DATA_BIND=10.0.2.1；
#    docker-compose.yml 改 mysql/redis 绑定并 docker compose up -d mysql redis；
#    确认 docker compose ps 全部正常、ss 显示 10.0.2.1:3306 / 10.0.2.1:6379。
cd /opt/dutyflow

# 1) 安装 k3s（可重复执行；先 --dry-run 看计划）
sudo bash scripts/m4_k3s_install.sh --dry-run
sudo bash scripts/m4_k3s_install.sh

# 2) 阿里云安全组放行入方向 TCP 30080（源 0.0.0.0/0）；不要放行 30002/3306/6379/6443

# 3) 构建镜像 → 导入 k3s → 生成 Secret → apply → 等 rollout → 自检
sudo bash scripts/m4_k8s_prepare.sh

# 4) 按输出核对 PASS；另可手工复验（见步骤 4~6）
kubectl -n dutyflow get pods,svc,deploy -o wide
```

整个流程约 10~20 分钟：k3s 安装 3~8 分钟（含系统镜像拉取）、镜像构建/导入 2~5 分钟、rollout 与自检 1~3 分钟。

## 5. 步骤 1：安装 k3s

### 5.1 脚本行为

`scripts/m4_k3s_install.sh`（bash，`set -euo pipefail`，可重复执行）：

1. 预检：root、`/etc/os-release`、systemd、`/var/lib` 磁盘、`rancher-mirror.rancher.cn` 可达性；
2. 写入 `/etc/rancher/k3s/registries.yaml`：`docker.io` → `https://docker.m.daocloud.io`、`https://docker.1ms.run`（已存在则先 `cp -a` 备份为 `registries.yaml.bak.<时间戳>`，再用 PyYAML 合并，保留原 `mirrors`/`configs`）；
3. 从 `https://rancher-mirror.rancher.cn` 下载 `k3s-install.sh` 并安装 k3s；
4. 安装参数固定为：
   ```text
   server --disable traefik --write-kubeconfig-mode 644 --tls-san 47.106.37.90
   ```
   **不 disable servicelb**（NodePort 30080/30002 依赖 klipper-lb）；不启用 traefik（避免占用 80/443，入口只走 NodePort）；
5. 启动并等待 Node Ready（最长约 180s）与 CoreDNS/kube-dns Running；
6. 若 CoreDNS 因国内拉不到系统镜像而 Pending/ImagePullBackOff：自动下载 `k3s-airgap-images-amd64.tar.gz`（校验 sha256）→ 放到 `/var/lib/rancher/k3s/agent/images/` → `k3s ctr images import` → 清理 kube-system 未就绪 Pod 后重试；`DF_AUTO_AIRGAP_FALLBACK=0` 可关闭此回退；
7. 输出 `k3s --version`、`kubectl get nodes -o wide`、`kubectl -n kube-system get pods -o wide`、安全组 30080 提醒与后续命令。

可选环境变量（`DF_*` 前缀，避免与 k3s 安装器的 `K3S_*`/`INSTALL_K3S_*` 冲突）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DF_PUBLIC_IP` | `47.106.37.90` | `--tls-san` 使用的公网 IP |
| `DF_K3S_VERSION` | `v1.37.4+k3s1` | pin 的 k3s 版本；镜像站缺该版本时自动回退 `channels/stable`；显式指定版本不可用则报错退出 |
| `DF_K3S_MIRROR_URL` | `https://rancher-mirror.rancher.cn` | 镜像站地址（可换 gh-proxy/自建） |
| `DF_SELINUX_RPM` | `auto` | `auto`：SELinux Enforcing 且 `rpm.rancher.io` 可达时允许装 `k3s-selinux`；`skip`：始终跳过并告警 |
| `DF_K3S_OFFLINE_BIN` | 空 | 离线 k3s 二进制路径（airgap 备选） |
| `DF_K3S_OFFLINE_IMAGES` | 空 | 离线系统镜像包路径（airgap 备选） |
| `DF_AUTO_AIRGAP_FALLBACK` | `1` | CoreDNS 就绪超时后自动下载并导入 airgap 系统镜像 |
| `DF_SKIP_READY_WAIT` | `0` | `1` = 装完不等 Ready（仅排障用） |

`--dry-run`：只做预检并打印计划，不写 `registries.yaml`、不安装、不改动系统；`--help` 打印脚本头部说明。

### 5.2 执行与验收

```bash
cd /opt/dutyflow
sudo bash scripts/m4_k3s_install.sh --dry-run   # 先看计划，确认镜像站可达、版本可用
sudo bash scripts/m4_k3s_install.sh
```

验收（脚本末尾也会输出）：

```bash
k3s --version
kubectl get nodes -o wide
kubectl -n kube-system get pods -o wide
cat /etc/rancher/k3s/registries.yaml
```

期望：节点 `Ready`（`control-plane,master`）、`kube-system` 下 `coredns`/`local-path-provisioner`/`metrics-server`/`svclb-*`（Service 创建后出现）为 `Running`；`registries.yaml` 含 `docker.m.daocloud.io` 与 `docker.1ms.run`。

### 5.3 下载失败 / airgap 备选

- 镜像站不可达：先查 DNS/出网；或换 `DF_K3S_MIRROR_URL`（如 `https://rancher-mirror.rancher.cn` 的代理/镜像）后重跑。
- 镜像站缺少 pin 版本：脚本自动回退 `stable` channel 对应版本；也可显式 `DF_K3S_VERSION=v1.30.6+k3s1` 重跑（较保守的稳定版本）。
- 完全离线（airgap）：在有网机器下载
  - `https://rancher-mirror.rancher.cn/k3s/v1.37.4-k3s1/k3s`
  - `https://rancher-mirror.rancher.cn/k3s/v1.37.4-k3s1/k3s-airgap-images-amd64.tar.gz`
  - `https://rancher-mirror.rancher.cn/k3s/v1.37.4-k3s1/sha256sum-amd64.txt`（校验用；版本号按实际替换，`+` 在 URL 中写 `-`）
  拷到 ECS 后：
  ```bash
  sudo DF_K3S_OFFLINE_BIN=/root/k3s \
       DF_K3S_OFFLINE_IMAGES=/root/k3s-airgap-images-amd64.tar.gz \
       bash scripts/m4_k3s_install.sh
  ```
  若连 `k3s-install.sh` 也无法下载，按官方 airgap 文档手工：`install -m 0755 k3s /usr/local/bin/k3s`、镜像包放 `/var/lib/rancher/k3s/agent/images/`、`INSTALL_K3S_SKIP_DOWNLOAD=true INSTALL_K3S_EXEC="server --disable traefik --write-kubeconfig-mode 644 --tls-san 47.106.37.90" sh k3s-install.sh`（或直接 `k3s server ...` 由 systemd 托管）。

## 6. 步骤 2：安全组放行 30080

1. 阿里云控制台 → ECS → 实例（`47.106.37.90`）→ 安全组 → 入方向 → 添加规则：
   - 协议类型：自定义 TCP；端口范围：`30080/30080`；授权对象：`0.0.0.0/0`；描述：`dutyflow-m4-market-entry`。
2. **不要**添加 `30002`、`3306`、`6379`、`6443` 的入方向规则。
3. 放行后从本机验证（k3s 已起、prepare 已跑完后）：
   ```bash
   curl -sS -o /dev/null -w '%{http_code}' http://47.106.37.90:30080/; echo
   ```
   期望 `200`。若本机 `127.0.0.1:30080` 通而公网不通，99% 是安全组未生效/规则写错端口。

## 7. 步骤 3：构建镜像、导入、创建 Secret 并部署

### 7.1 脚本行为（幂等，可重复执行）

`scripts/m4_k8s_prepare.sh`（在 `/opt/dutyflow` 以 root 执行）：

1. **前置检查**：root、`deploy/k8s/00-namespace.yaml`、`.env`、`docker`、`k3s`、`kubectl`、kubeconfig（`/etc/rancher/k3s/k3s.yaml`）、节点可访问；
2. **构建/准备镜像**（使用独立 `:local` tag，不影响 Compose 正在用的 `dutyflow-app:latest` 等）：
   - `nginx:1.27-alpine`：本地已有则跳过，否则 `docker pull`（走 `/etc/docker/daemon.json` 的 registry-mirrors）；
   - `docker build -t dutyflow-market-query-svc:local demo/market-query-svc`；
   - `docker build -t dutyflow-app:local .`（直接 build 保证包含最新 `app/executors/` 代码）；
   - 预检：`docker run --rm --entrypoint python dutyflow-app:local -c "import kubernetes, app.executors.worker, app.executors.nginx_reloader"`，失败会打印完整输出并终止（`DF_SKIP_IMPORT_CHECK=1` 可跳过）；
3. **导入 k3s containerd**：`docker save nginx:1.27-alpine dutyflow-market-query-svc:local dutyflow-app:local | k3s ctr images import -`，再 `k3s ctr images ls -q` 校验 `docker.io/library/nginx:1.27-alpine`、`docker.io/library/dutyflow-market-query-svc:local`、`docker.io/library/dutyflow-app:local` 三个都在；
4. **生成 Secret `dutyflow-runtime`**（见 7.3，不落盘、不打印、不进 git）；
5. **按顺序 apply**：`00-namespace` → Secret → `10-rbac` → `30-market-query-svc.yaml`（先建 Service，避免 nginx 启动时解析 upstream 失败）→ `kubectl apply -f deploy/k8s/`（其余资源）；**镜像更新自动生效**：脚本在构建前后对比本地镜像 ID，若本次 `docker build` 产生了新镜像（`IMAGES_CHANGED=1`），对 apply 前**已存在**的 Deployment 执行 `rollout restart`（同 `:local` tag + `imagePullPolicy: Never` 的旧 Pod 不会自动切到新导入镜像；首次部署不重启）；若 Secret 的 URL 有变化且 executor 未因镜像变化重启过，则 `rollout restart deploy/executor`；
6. **等待 rollout**：`market-query-svc` → `market-entry` → `executor`，各 `--timeout=120s`；
7. **自检**：`127.0.0.1:30080/` 200、`127.0.0.1:30002/healthz` 200、RBAC can-i（10 条）、executor 到 `10.0.2.1:3306/6379` 的 TCP 连通性（`kubectl exec` 探针）；
8. 打印 `kubectl -n dutyflow get pods,svc,deploy -o wide` 与 PASS/FAIL 汇总；**任一失败退出码非 0**。

可选环境变量：`DF_SKIP_BUILD=1`（跳过 build/pull，复用本地镜像；**不检测镜像变化**，若手工换过镜像需自行 `kubectl -n dutyflow rollout restart deploy/<name>`）、`DF_SKIP_IMPORT_CHECK=1`、`DF_POD_DATA_HOST=10.0.2.1`、`DF_KUBECONFIG=/etc/rancher/k3s/k3s.yaml`。

```bash
cd /opt/dutyflow
sudo bash scripts/m4_k8s_prepare.sh
```

### 7.2 为什么用「docker build + save/import」而不是让 k3s 拉镜像

- ECS 到 Docker Hub 直连不可用；k3s containerd 的 `registries.yaml` 只是为系统镜像（coredns、pause、local-path、metrics-server 等）准备的兜底；
- 业务镜像在宿主机用 Docker 构建/拉取（Docker 已配置 registry-mirrors，且构建缓存现成），`docker save | k3s ctr images import -` 一次导入；
- manifests 全部 `imagePullPolicy: Never`：kubelet 只用本地 containerd 镜像，**不会**因镜像站抖动触发 `ImagePullBackOff`；若导入缺失，Pod 会报 `ErrImageNeverPull`，重新执行 `m4_k8s_prepare.sh` 即可。

### 7.3 Secret `dutyflow-runtime` 与数据面 URL 规则

脚本从 `.env` 读取 `MYSQL_USER`（缺省 `dutyflow`）、`MYSQL_DATABASE`（缺省 `dutyflow`）、`MYSQL_PASSWORD`（必填）、`REDIS_URL`（可选），生成两个值：

```text
DATABASE_URL=mysql+pymysql://<MYSQL_USER>:<urlencode(MYSQL_PASSWORD)>@10.0.2.1:3306/<MYSQL_DATABASE>?charset=utf8mb4
REDIS_URL=redis://10.0.2.1:6379/0
```

- 密码做 URL 编码（`p@ss/w:rd` → `p%40ss%2Fw%3Ard`）；`REDIS_URL` 若 `.env` 里已有 `redis://redis:6379` 形式，会把主机替换为 `10.0.2.1:6379`；
- 创建方式：`kubectl -n dutyflow create secret generic dutyflow-runtime --from-literal=DATABASE_URL=... --from-literal=REDIS_URL=... --dry-run=client -o yaml | kubectl apply -f -`；
- **值不落盘到仓库、不打印到日志**；脚本只输出 host/db 等非敏感信息；
- `deploy/k8s/` 中**没有** Secret 清单，只有 `40-executor.yaml` 的 `secretKeyRef` 引用；删除/重建 Secret 后 executor 需 `rollout restart`（脚本在 URL 变化时会自动重启）。

### 7.4 预期 PASS 列表（prepare 末尾）

```text
PASS  rollout deploy/market-query-svc
PASS  rollout deploy/market-entry
PASS  rollout deploy/executor
PASS  行情入口 normal 模式: GET http://127.0.0.1:30080/ → HTTP 200
PASS  行情服务健康检查: GET http://127.0.0.1:30002/healthz → HTTP 200 body={...}
PASS  RBAC: executor patch deployments -n dutyflow → yes
PASS  RBAC: executor get secrets -n dutyflow → no
PASS  RBAC: executor patch deployments -n default → no
PASS  RBAC: executor get deployments -n kube-system → no（无跨 namespace 权限）
PASS  RBAC: executor patch configmaps/market-entry-conf -n dutyflow → yes
PASS  RBAC: executor patch configmaps/other-conf -n dutyflow → no（resourceNames 限制生效）
PASS  RBAC: executor delete pods -n dutyflow → no
PASS  RBAC: executor create pods --subresource=exec -n dutyflow → no
PASS  RBAC: market-entry get configmaps/market-entry-conf -n dutyflow → yes
PASS  RBAC: market-entry patch configmaps/market-entry-conf -n dutyflow → no
PASS  executor → 10.0.2.1:3306（MySQL）与 :6379（Redis）连通
```

> 若个别 PASS 变 FAIL：脚本会打印诊断并最终以非 0 退出；按步骤 7 对症处理后**重跑 prepare**（幂等）。

## 8. 步骤 4：验证 Pods / Service / Deployment

```bash
kubectl -n dutyflow get pods -o wide
kubectl -n dutyflow get svc -o wide
kubectl -n dutyflow get deploy -o wide
kubectl -n dutyflow get configmap market-entry-conf -o jsonpath='{.data.mode}'; echo
```

期望：

- `market-query-svc-*`：`1/1 Running`，`READY` 列；
- `market-entry-*`：`2/2 Running`（nginx + reloader 两个容器）；
- `executor-*`：`1/1 Running`，重启次数 0（若 1 次后稳定，看日志确认是否首次拉取 K8s API/DB 慢）；
- Service：`market-entry` `NodePort 10.96.x.x:80 → 30080/TCP`，`market-query-svc` `...:9102 → 30002/TCP`；
- `mode` 为 `normal`；
- 镜像列显示 `dutyflow-app:local` 等本地名（`imagePullPolicy: Never`）。

```bash
# 关键日志（正常时无 ERROR）
kubectl -n dutyflow logs deploy/market-entry -c nginx --tail=30
kubectl -n dutyflow logs deploy/market-entry -c reloader --tail=30
kubectl -n dutyflow logs deploy/executor --tail=30
```

## 9. 步骤 5：RBAC 自检

`kubectl auth can-i` 的语法是 `kubectl auth can-i VERB [TYPE | TYPE/NAME | NONRESOURCEURL]`：`resourceNames` 限制用 `TYPE/NAME` 形式验证（**没有** `--resource-name` 选项）；子资源用 `--subresource=exec`（用 `pods/exec` 会被当成名为 `exec` 的 Pod）。

```bash
# 核心三条
kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor patch deployments -n dutyflow   # 期望 yes
kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor get secrets -n dutyflow       # 期望 no
kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor patch deployments -n default  # 期望 no

# 扩展七条（与核心三条一起，构成 prepare 的全部 10 条 can-i 自检）：resourceNames / 越权 / 跨 namespace
kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor patch configmaps/market-entry-conf -n dutyflow  # 期望 yes
kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor patch configmaps/other-conf -n dutyflow        # 期望 no
kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor delete pods -n dutyflow                        # 期望 no
kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor create pods --subresource=exec -n dutyflow     # 期望 no
kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor get deployments -n kube-system                  # 期望 no
kubectl auth can-i --as=system:serviceaccount:dutyflow:market-entry get configmaps/market-entry-conf -n dutyflow         # 期望 yes
kubectl auth can-i --as=system:serviceaccount:dutyflow:market-entry patch configmaps/market-entry-conf -n dutyflow       # 期望 no
```

权限边界（与 `deploy/k8s/10-rbac.yaml` 一一对应，均为 namespace 级 Role，无 ClusterRole/ClusterRoleBinding）：

| SA | 允许 | 明确禁止 |
| --- | --- | --- |
| `dutyflow-executor` | `pods` get/list；`deployments` get/patch；`replicasets` get/list；`configmaps` get/patch **仅** `market-entry-conf`；`events` list | `secrets`、`pods/exec`、`delete`、任何跨 namespace、`cluster-admin`、其它 ConfigMap |
| `market-entry`（reloader） | `configmaps` get **仅** `market-entry-conf` | 写 ConfigMap、Deployment、Secret、任何其它资源 |

若 `get secrets` 返回 `yes`：检查是否误 apply 了带 ClusterRoleBinding 的清单（`kubectl get clusterrolebinding | grep dutyflow` 应为空）；确认 `10-rbac.yaml` 的 `roleRef.kind: Role`。

## 10. 步骤 6：维护页 / 行情入口 / 回滚演练自检

### 10.1 normal 模式

```bash
# 1) 行情入口（经 nginx → market-query-svc）
curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:30080/; echo                       # 期望 200
curl -sS http://127.0.0.1:30080/healthz; echo                                                # 期望 200 且含 version
curl -sS 'http://127.0.0.1:30080/quote?symbol=600519.SH'; echo                               # 期望行情 JSON
curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:30080/nginx-health; echo            # 期望 200（本地返回 ok）
# 2) NodePort 30002 仅本机/集群内探测（不对外）
curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:30002/healthz; echo                 # 期望 200
# 3) 公网入口（安全组放行 30080 后）
curl -sS -o /dev/null -w '%{http_code}' http://47.106.37.90:30080/; echo                     # 期望 200
```

### 10.2 手工切维护页并恢复（验证 503 与维护页内容）

> 该操作等价于 M4 runbook 的 `nginx.enable_maintenance` / `nginx.disable_maintenance`；**验收后务必恢复 `normal`**，否则行情入口持续 503。

```bash
# 1) 切到 maintenance（patch ConfigMap 的 mode 字段）
kubectl -n dutyflow patch configmap market-entry-conf --type merge -p '{"data":{"mode":"maintenance"}}'

# 2) 等 reloader 生效（RELOAD_INTERVAL_SECONDS=2；通常 2~6s）
for i in $(seq 1 15); do
  code=$(curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:30080/ || true)
  echo "try $i: HTTP $code"
  [ "$code" = "503" ] && break
  sleep 1
done

# 3) 断言维护页内容与健康探针
curl -sS http://127.0.0.1:30080/ | grep -q '行情服务维护中，请稍后重试' && echo MAINT_PAGE_OK
curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:30080/nginx-health; echo           # 期望 200
curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:30080/maintenance.html; echo      # 期望 404（internal 限制，只能经 error_page 访问）
kubectl -n dutyflow get pods -l app=market-entry -o wide                                    # 仍 2/2 Running、不重启

# 4) 恢复 normal
kubectl -n dutyflow patch configmap market-entry-conf --type merge -p '{"data":{"mode":"normal"}}'
for i in $(seq 1 15); do
  code=$(curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:30080/ || true)
  echo "try $i: HTTP $code"
  [ "$code" = "200" ] && break
  sleep 1
done
curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:30080/; echo                       # 期望 200
```

说明：`/maintenance.html` 在维护配置里是 `location = /maintenance.html { internal; }`，外部直接访问返回 404；页面只通过 `error_page 503 /maintenance.html` 输出，因此 `curl /` 得到 503 且 body 含「行情服务维护中，请稍后重试」。

### 10.3 与执行器、回滚演练的配合

- **执行器**：`executor` 以 `python -m app.executors.worker --loop` 常驻（`--once` 优先），每 `EXECUTOR_POLL_SECONDS=2` 轮询，用 Redis 锁（`EXECUTOR_LOCK_TTL_SECONDS=120`）；`kubectl -n dutyflow logs deploy/executor -f` 可观察执行步骤。
- **回滚演练**：`market-query-svc` 的 `APP_VERSION=v1-good`、`DEFAULT_LATENCY_MS=0` 是普通 env 字面值。Lead 的演练会用 `kubectl set env` / patch 把 env 改成坏值（生成新 revision），再由 runbook `rollback-market-query` 执行 `rollout undo` 回上一版。
  ```bash
  kubectl -n dutyflow rollout history deploy/market-query-svc
  kubectl -n dutyflow set env deploy/market-query-svc APP_VERSION=v1-bad DEFAULT_LATENCY_MS=800
  kubectl -n dutyflow rollout status deploy/market-query-svc --timeout=120s
  kubectl -n dutyflow rollout history deploy/market-query-svc
  ```
  - `revisionHistoryLimit: 10`（契约要求 ≥5）；env 变更会生成新 revision 并触发滚动更新（`maxUnavailable: 0, maxSurge: 1`）；
  - 「上一版也是坏版」场景：连续两次坏 env 变更后，undo 只会回到上一次坏版——这是 runbook 语义，不是部署包问题；需要时用 `rollout undo --to-revision=<好版本>`。
  - 手工 `set env` 会改变 live 状态；演练结束如需还原，建议 `kubectl set env deploy/market-query-svc APP_VERSION=v1-good DEFAULT_LATENCY_MS=0` 或 `rollout undo` 到基准 revision，并确认 `kubectl -n dutyflow get deploy market-query-svc -o jsonpath='{.spec.template.spec.containers[0].env}'`。
- **不要把演练中的手工 patch 当成常态**：手工把 `mode` 改成 maintenance 后，必须恢复 `normal`；正常演练由 runbook 自动完成并校验。

## 11. 步骤 7：常见故障排查

先跑三件套：`kubectl -n dutyflow get pods -o wide`、`kubectl -n dutyflow describe pod <pod>`、`kubectl -n dutyflow logs <pod> [-c nginx|-c reloader] --tail=50`。

### 11.1 镜像问题（`ErrImageNeverPull` / `ImagePullBackOff`）

- 现象：Pod `ErrImageNeverPull` 或 `ImagePullBackOff`；`describe` 提示 `image not found` / `pull access denied`。
- 原因：镜像未导入 k3s containerd，或导入名与 manifests 不一致；`nginx:1.27-alpine` 未 pull 成功。
- 排查/修复：
  ```bash
  k3s ctr images ls -q | grep -E 'nginx|dutyflow'
  docker images | grep -E 'nginx|dutyflow'
  sudo bash scripts/m4_k8s_prepare.sh        # 重新 build/导入（幂等）
  kubectl -n dutyflow delete pod -l app=market-query-svc   # 让 kubelet 重新创建（镜像 Never 时需重建 Pod）
  ```
- 若 `docker pull nginx:1.27-alpine` 失败：`cat /etc/docker/daemon.json` 确认 registry-mirrors；`docker pull docker.m.daocloud.io/library/nginx:1.27-alpine` 后 `docker tag` 成 `nginx:1.27-alpine`；或换用本机已有的 `nginx:1.27-alpine` 镜像（`docker save nginx:1.27-alpine | k3s ctr images import -`）。

### 11.2 `registries.yaml` / 系统镜像 / k3s 启动失败

- 现象：`systemctl status k3s` 失败；`journalctl -u k3s -n 100 --no-pager` 出现 `registries.yaml` 解析错误、`failed to get sandbox image`、`coredns` Pending。
- 检查：
  ```bash
  cat /etc/rancher/k3s/registries.yaml
  k3s ctr images ls -q | head -n 30
  systemctl status k3s --no-pager
  journalctl -u k3s -n 100 --no-pager
  ```
- `registries.yaml` 必须是合法 YAML（`mirrors:` 下 `docker.io:` 的 `endpoint:` 列表）；脚本已做备份合并，若手工改坏，可恢复 `ls -l /etc/rancher/k3s/registries.yaml.bak.*` 中最近一份后 `systemctl restart k3s`。
- `k3s` 启动失败的常见原因：
  - 端口占用：6443/10250 被占（`ss -lntp | grep -E ':6443|:10250'`）；
  - cgroup v2 / SELinux：Rocky 9 默认 cgroup v2，k3s 支持；SELinux Enforcing 且未装 `k3s-selinux` 时安装器会告警/跳过，若 kubelet 报 SELinux 拒绝：`ausearch -m avc -ts recent`，或临时 `setenforce 0` 验证，长期方案 `dnf install -y k3s-selinux`（`rpm.rancher.io` 可达时）后 `systemctl restart k3s`；
  - 磁盘/内存不足：`df -h /var/lib`、`free -h`、`journalctl -u k3s | grep -i -E 'disk|memory|pressure'`；
  - 重复安装导致配置残留：`/etc/rancher/k3s/config.yaml` 若存在手工参数，会与 `INSTALL_K3S_EXEC` 叠加；检查该文件。
- CoreDNS 长期 Pending：`kubectl -n kube-system describe pod -l k8s-app=kube-dns` 看是否拉系统镜像失败；执行 `DF_AUTO_AIRGAP_FALLBACK=1 bash scripts/m4_k3s_install.sh` 触发 airgap 系统镜像回退，或手工下载 `k3s-airgap-images-amd64.tar.gz` 到 `/var/lib/rancher/k3s/agent/images/` 后 `systemctl restart k3s`。

### 11.3 NodePort 30080 不通

- 现象：`curl 127.0.0.1:30080` 无响应/超时；`curl 47.106.37.90:30080` 超时；`curl 127.0.0.1:30080` 通但公网不通。
- 排查顺序：
  ```bash
  kubectl -n dutyflow get svc market-entry -o wide            # NodePort 30080、Endpoints 是否有 IP
  kubectl -n dutyflow get endpoints market-entry              # 应有 Pod IP:80
  kubectl -n kube-system get ds | grep svclb                  # klipper-lb（servicelb）DaemonSet 应存在且 Ready
  kubectl -n kube-system get pods -o wide | grep svclb
  curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:30080/; echo
  curl -sS -o /dev/null -w '%{http_code}' http://10.0.2.1:30080/; echo
  iptables -t nat -S | grep 30080 | head
  ```
  - 本机 `127.0.0.1:30080` 不通：`market-entry` Pod 是否 Ready、Endpoints 是否空、svclb 是否在跑、是否误 `--disable servicelb`（本部署包未禁用）；`journalctl -u k3s -n 100 --no-pager | grep -i servicelb`。
  - 本机通、`10.0.2.1:30080` 通、公网不通：安全组未放行 30080（步骤 2），或规则端口写错；确认后重试。
  - `iptables` 规则存在但无响应：检查 `firewalld` 是否被意外开启（应为 inactive：`systemctl is-active firewalld`）。

### 11.4 executor 连不上 MySQL/Redis（`10.0.2.1:3306/6379`）

- 现象：executor 日志 `Can't connect to MySQL server on '10.0.2.1'` / `Error connecting to Redis`；`prepare` 的 data-plane 自检 FAIL。
- 排查：
  ```bash
  # 宿主机：确认绑定在 10.0.2.1 而不是仅 127.0.0.1
  ss -lntp | grep -E ':3306|:6379'
  docker compose ps mysql redis
  grep -E '^(DUTYFLOW_DATA_BIND|MYSQL_USER|MYSQL_DATABASE)=' /opt/dutyflow/.env   # 只看非敏感项，不要 cat .env
  docker compose config | grep -A2 -E '3306|6379'
  # 从 Pod 内探 TCP
  kubectl -n dutyflow exec deploy/executor -- python -c "import socket; socket.create_connection(('10.0.2.1', 3306), 3).close(); socket.create_connection(('10.0.2.1', 6379), 3).close(); print('ok')"
  # Secret 是否存在、key 是否齐全（不要打印值）
  kubectl -n dutyflow get secret dutyflow-runtime -o jsonpath='{.data}' | tr ',' '\n' | cut -d: -f1
  ```
- 修复：`.env` 加 `DUTYFLOW_DATA_BIND=10.0.2.1` → `docker compose up -d mysql redis`（会重建容器）→ 重跑 `sudo bash scripts/m4_k8s_prepare.sh`（会重算 Secret，变化时自动 `rollout restart deploy/executor`）。
- 若 `ss` 显示 `10.0.2.1:3306` 但 Pod 仍不通：`ip -4 addr` 确认 10.0.2.1 在网卡上（`eth0`）；`iptables -S INPUT | grep -E '3306|6379'` 看是否有 Docker 插入的拒绝规则（`DOCKER-USER` 链）；`firewalld` 应为 inactive。
- 认证失败（`Access denied`）：`.env` 的 `MYSQL_PASSWORD` 与 mysql 初始化密码不一致（改过 `.env` 但 mysql 数据卷未重建）；核对 Compose mysql 的 `MYSQL_PASSWORD` 来源（两处须一致），必要时改回一致后重跑 prepare。**不要在聊天/文档/日志里粘贴密码。**
- Redis 认证：当前 `REDIS_URL=redis://10.0.2.1:6379/0` 假定 Compose redis 无密码；若 `.env` 的 `REDIS_URL` 带密码，脚本会保留 `redis://<user>:<pass>@10.0.2.1:6379/...` 形式（仅替换主机）。

### 11.5 executor 其他 CrashLoop / 执行失败

```bash
kubectl -n dutyflow logs deploy/executor --tail=80
kubectl -n dutyflow describe pod -l app=executor | tail -n 40
kubectl -n dutyflow get deploy executor -o jsonpath='{.spec.template.spec.containers[0].command}'; echo
```

- `unrecognized arguments: --loop`：`dutyflow-app:local` 是旧镜像/旧代码；重跑 prepare（重新 build）并删 Pod 重建。
- `Forbidden` / `cannot patch resource`：RBAC 未生效或 SA 挂错；`kubectl auth can-i` 复验（步骤 5），确认 `serviceAccountName: dutyflow-executor`。
- `ModuleNotFoundError: kubernetes`：`requirements.txt` 缺包或镜像构建未安装；`docker run --rm --entrypoint python dutyflow-app:local -c "import kubernetes"` 验证。
- `TypeError`/DB 表缺失：数据库迁移未执行（M4 新表 `sql/004_m4_executor.sql`）；在宿主机执行 `docker compose exec -T app python scripts/migrate.py`（与 M3 相同；应用尚未执行的 `sql/*.sql`）或按 Lead 的 M4 准备脚本执行，再 `kubectl -n dutyflow rollout restart deploy/executor`。
- `rollout undo` 无历史：`market-query-svc` 只有 1 个 revision（从未改过 env/镜像）；按 10.3 先制造一次新 revision。
- 回滚步骤失败且 `execution_error` 含 `K8s api_error: 回滚 Deployment ... 失败：500 Internal Server Error`（`smoke_m4.py` 报「回滚计划未成功：rolled_back」）：旧版 `_to_dict` 先调用 K8s 模型的 `to_dict()`，得到 snake_case + null 字段（如 `container_port`）的 patch body，被 API server 以 unknown field 拒绝（2026-12-28 已修复，见 `docs/M4-EXECUTOR.md` 第 13 节）。升级到 `57e69f8` 及以后并重跑 `sudo bash scripts/m4_k8s_prepare.sh` 重建/导入 `dutyflow-app:local` 即可；修复后的报错会带出 API server 的 `Status.message`。

### 11.6 market-entry（nginx/reloader）异常

- nginx `CrashLoopBackOff`：
  - `kubectl -n dutyflow logs deploy/market-entry -c nginx --tail=50`；
  - `host not found in upstream "market-query-svc"`：`market-query-svc` Service 未创建/被删；`kubectl -n dutyflow get svc market-query-svc`，`kubectl apply -f deploy/k8s/30-market-query-svc.yaml` 后删除 market-entry Pod 重建；
  - `open() "/run/nginx/nginx.pid" failed`：`nginx-run` emptyDir 未挂到 `/run/nginx`（检查 `20-market-entry.yaml` 的 volumeMounts 是否被改）；
  - `nginx: [emerg] unknown directive`：`nginx.conf`/`mode.conf` 被 ConfigMap 改坏；`kubectl -n dutyflow get configmap market-entry-conf -o jsonpath='{.data.nginx\.conf}'` 与仓库对照，`kubectl apply -f deploy/k8s/20-market-entry.yaml` 恢复后**必须** `kubectl -n dutyflow rollout restart deploy/market-entry`（`nginx.conf` 用 `subPath` 挂载，ConfigMap 更新不会热更新进运行中的 Pod）；
- reloader `CrashLoopBackOff`：`kubectl -n dutyflow logs deploy/market-entry -c reloader --tail=50`；常见 `Forbidden`（SA 不是 `market-entry` 或 Role 未 apply）、`ModuleNotFoundError`（旧镜像）；
- 30080 返回 503 但不想维护：`kubectl -n dutyflow get configmap market-entry-conf -o jsonpath='{.data.mode}'` 若为 `maintenance`，按 10.2 恢复 `normal`；若 mode 已是 normal 但 5s 后仍 503：看 reloader 日志是否成功写 `mode.conf`/reload，`kubectl -n dutyflow exec deploy/market-entry -c nginx -- sh -c 'cat /etc/nginx/conf.d/mode.conf'`；
- 30080 返回 502：upstream 不可用（`market-query-svc` 未 Ready/正在滚动），`kubectl -n dutyflow get pods -l app=market-query-svc`；
- 维护页中文乱码：确认 `maintenance.html` 含 `<meta charset="utf-8">` 且 nginx 返回 `Content-Type: text/html`；`curl -sSI http://127.0.0.1:30080/ | grep -i content-type`。
- **修改 ConfigMap 后哪些立即生效、哪些要重启**：`mode` 字段、`mode-normal.conf`、`mode-maintenance.conf`、`maintenance.html` 由 reloader 每 2s 读取并写入共享 `emptyDir`，`kubectl patch`/`apply` 后自动生效（无需重启）；`nginx.conf` 通过 `subPath` 挂载到 `/etc/nginx/nginx.conf`，**不会**随 ConfigMap 热更新，修改后需 `kubectl -n dutyflow rollout restart deploy/market-entry`（或删除 Pod 让其重建）。

### 11.7 其他

- `sudo bash scripts/m4_k3s_install.sh` 中途报 `kubectl: command not found`，或紧接着 `m4_k8s_prepare.sh` 报 `未找到 k3s`：Rocky/RHEL 的 `sudo` 会用 `secure_path` 重置 `PATH`（默认**不含** `/usr/local/bin`），而 k3s 安装器把 `k3s`/`kubectl` 放在 `/usr/local/bin`。此时 k3s 往往已经装好并在运行（`journalctl -u k3s` 可见 server 日志、CoreDNS 已创建），只是脚本找不到 `kubectl` 导致 Ready 等待超时。仓库里的 M4 脚本已自动补 `PATH` 并兜底创建 `kubectl` 软链（`export PATH="/usr/local/bin:/usr/local/sbin:$PATH"`）；云上若仍是旧脚本，先 `git fetch https://github.com/2088194197-boop/dutyflow.git main && git merge --ff-only FETCH_HEAD` 再重跑 `sudo bash scripts/m4_k3s_install.sh`（幂等）。临时绕过：`sudo env PATH="/usr/local/bin:$PATH" bash scripts/m4_k8s_prepare.sh`，或直接以 root 身份运行（不加 `sudo`）。若软链缺失：`ln -sf /usr/local/bin/k3s /usr/local/bin/kubectl`；手动补 kubeconfig：`mkdir -p /root/.kube && ln -sf /etc/rancher/k3s/k3s.yaml /root/.kube/config`。
- prepare 末尾报 `PASS=15 FAIL=1` 但人工复核入口、30002/healthz、RBAC 10 条、数据面都正常：多为 rollout 刚结束时 NodePort/Endpoints 尚未同步导致的瞬时 `000/503`，或 `kubectl auth can-i` 输出带了 Warning 前缀行导致整串比较不等。仓库已加固：`check_http_entry` / `check_http_health` 对 200 最多重试 5 次（间隔 2s），`check_rbac` 只取 can-i 输出的最后一行。若仍出现 FAIL，按 FAIL 行定位后重跑 prepare（幂等）；不要只凭 `PASS=15 FAIL=1` 判断部署失败，先看 FAIL 是哪一项。
- `kubectl` 连接失败：`export KUBECONFIG=/etc/rancher/k3s/k3s.yaml`（脚本已设）；检查 `systemctl status k3s`；
- `kubectl apply` 报 `namespace "dutyflow" not found`：先 `kubectl apply -f deploy/k8s/00-namespace.yaml` 或直接重跑 prepare；
- 磁盘告警：`k3s ctr images ls` 与 `docker images` 会各存一份镜像；`/var/lib` 紧张时清理旧镜像（`k3s ctr images rm <ref>`、`docker rmi`），勿删 `/var/lib/rancher/k3s` 下的数据目录；
- k3s 与 Docker 共存：二者都监听 iptables/网桥（`cni0`/`flannel.1` vs `docker0`），已在本机验证可共存；若自定义 iptables 规则，确保 `FORWARD` 默认策略未改。

## 12. 步骤 8：卸载与清理

### 12.1 只卸载 M4 的 K8s 资源（保留 k3s 与 Compose）

```bash
kubectl delete -f deploy/k8s/ --ignore-not-found
kubectl -n dutyflow delete secret dutyflow-runtime --ignore-not-found
kubectl delete namespace dutyflow --ignore-not-found   # 删除 namespace 会一并删除其中所有资源（含 ConfigMap/Secret）
```

`deploy/k8s/` 不含 Secret；Secret 需单独删。**不要**用 `kubectl delete -f deploy/k8s/` 之外的方式误删 Compose 资源（k3s 与 Compose 完全隔离，kubectl 不会触碰 Docker 容器）。

### 12.2 卸载 k3s（保留 Compose、代码与数据）

```bash
# 1) 先删 M4 资源（同上），避免卸载后残留；
# 2) 官方卸载脚本（安装器会生成 /usr/local/bin/k3s-uninstall.sh）
sudo /usr/local/bin/k3s-uninstall.sh
# 3) 可选清理残留镜像数据（卸载脚本通常已清 /var/lib/rancher/k3s；确认后再删）
sudo ls -la /var/lib/rancher/k3s 2>/dev/null || true
# 4) 清理 kubeconfig 软链（若由脚本创建）
sudo rm -f /root/.kube/config
```

- **保留**：`/opt/dutyflow` 代码与 `.env`、Docker/Compose 栈与数据卷（`mysql`/`redis` 数据）、`/etc/docker/daemon.json`、`/etc/rancher/k3s/registries.yaml`（可留可删，下次安装会备份合并）；
- 若 `.env` 的 `DUTYFLOW_DATA_BIND=10.0.2.1` 是专为 k3s 加的，卸载 k3s 后可按需改回 `127.0.0.1` 并 `docker compose up -d mysql redis`（不强制；保持 `10.0.2.1` 也可，只是 mysql/redis 暴露在 VPC 私网，安全组不放行即可）；
- 安全组：可撤销 30080 入方向规则（不影响现有 8080）；30002 从未放行则无需操作；
- 卸载后自检：`kubectl` 不可用属正常；`docker compose ps` 仍全部正常；`curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8080/` 原控制台应正常。

### 12.3 彻底清理（重装 k3s 前）

```bash
sudo /usr/local/bin/k3s-uninstall.sh || true
sudo rm -rf /var/lib/rancher/k3s /etc/rancher/k3s /var/lib/cni /etc/cni/net.d
sudo rm -f /root/.kube/config
```

## 13. 运维速查

```bash
# 查看状态
kubectl -n dutyflow get pods,svc,deploy -o wide
kubectl -n dutyflow get configmap market-entry-conf -o jsonpath='{.data.mode}'; echo
kubectl -n dutyflow rollout history deploy/market-query-svc
kubectl -n dutyflow rollout status deploy/market-entry --timeout=120s

# 日志
kubectl -n dutyflow logs deploy/market-entry -c nginx --tail=50 -f
kubectl -n dutyflow logs deploy/market-entry -c reloader --tail=50 -f
kubectl -n dutyflow logs deploy/executor --tail=50 -f
kubectl -n dutyflow logs deploy/market-query-svc --tail=50 -f

# 手动切维护/恢复（等价 runbook 动作；验收后恢复 normal）
kubectl -n dutyflow patch configmap market-entry-conf --type merge -p '{"data":{"mode":"maintenance"}}'
kubectl -n dutyflow patch configmap market-entry-conf --type merge -p '{"data":{"mode":"normal"}}'

# 重新部署（代码/镜像更新后）
# prepare 会 build → save/import；若本地镜像 ID 变化且 Deployment 已存在，自动 rollout restart 对应 Deployment
cd /opt/dutyflow && sudo bash scripts/m4_k8s_prepare.sh
# 仅改了 manifest / ConfigMap：
kubectl apply -f deploy/k8s/
# 若改了 ConfigMap 里的 nginx.conf（subPath 挂载，不热更新），再执行：
kubectl -n dutyflow rollout restart deploy/market-entry
# 仅改了 Secret：
sudo bash scripts/m4_k8s_prepare.sh        # 或手工 create secret + rollout restart deploy/executor
```

## 14. 安全边界与设计决定

| 决定 | 原因 |
| --- | --- |
| Secret 不进 git | `DATABASE_URL`/`REDIS_URL` 含 `MYSQL_PASSWORD`；由 `m4_k8s_prepare.sh` 运行时从 `.env` 生成并 `kubectl create secret`；`.env` 已在 `.gitignore` |
| 两个独立 SA，不用 `default` | executor 需要 patch Deployment/ConfigMap；reloader 只需要读 ConfigMap；最小权限、互不复用 |
| Role 而非 ClusterRole | 仅 namespace `dutyflow` 内操作；无 ClusterRoleBinding，杜绝 `cluster-admin`；`configmaps` 用 `resourceNames: [market-entry-conf]` 精确到单个对象 |
| 禁止 `secrets` / `pods/exec` / `delete` | executor 不需要读取 Secret（由 kubelet 注入）、不需要进入容器、不需要删资源；已被 can-i 自检覆盖 |
| 数据面绑 `10.0.2.1` 而非 `0.0.0.0` | 仅 VPC 私网可达；安全组不放行 3306/6379；避免公网暴露数据库 |
| `imagePullPolicy: Never` + 本地导入 | 云上直连 Docker Hub 不可用；避免运行时拉镜像抖动；镜像由宿主机 Docker（已有 mirror）构建/拉取 |
| 标准 k3s（containerd），非 `--docker` | containerd 是 k3s 默认且稳定；`--docker` 为已弃用实验特性；本地镜像通过 `ctr images import` 导入 |
| 不禁用 servicelb，禁用 traefik | NodePort 30080/30002 依赖 klipper-lb；traefik 会占用 80/443 且本部署不需要 Ingress |
| 无 NetworkPolicy（未写 `50-networkpolicy.yaml`） | 单节点 + 单 namespace 内三个工作负载互访简单；k3s 默认 CNI 支持 NetworkPolicy，但启用后需精确放行 DNS（kube-dns 53）、API server（6443）、数据面（10.0.2.1:3306/6379）与 NodePort 探测，易误伤；当前以 RBAC + 安全组 + 私网绑定为边界。如后续需要，可增加 `50-networkpolicy.yaml` 做 ingress 到 9102/80、egress 到 10.0.2.1:3306/6379 的白名单 |
| 不写 `hostNetwork` / 不入侵宿主机 | k3s Pod 网络与 Compose 隔离，唯一跨边界是私网 `10.0.2.1` 数据面 |
| 备份：`registries.yaml` 备份合并 | 不覆盖已有镜像源/私有仓库配置 |

## 15. 契约对齐与已知限制

| 项 | 现状 | 说明 |
| --- | --- | --- |
| Deployment 名 | `executor` / `market-entry` / `market-query-svc`；Namespace `dutyflow` | 与 Lead 的 app/runbooks/脚本契约一致 |
| worker 入口 | `python -m app.executors.worker --loop` | 与 `runbook_run_page` 的 `data-watch-interval=3000`、`scripts/smoke_m4.py` 的 `kubectl -n dutyflow` 约定一致；`worker.py` docstring 已改为实际 Deployment 名 `executor` |
| 镜像更新（同 `:local` tag） | `m4_k8s_prepare.sh` 对比构建前后镜像 ID，变化时对已存在的 Deployment 自动 `rollout restart`；`DF_SKIP_BUILD=1` 不检测 | `imagePullPolicy: Never` 下旧 Pod 不会因 containerd 里同 tag 镜像被替换而自动重启，依赖此机制；手工 `k3s ctr images import` 后需自行 `kubectl -n dutyflow rollout restart deploy/<name>` |
| `APP_VERSION` / `DEFAULT_LATENCY_MS` | 30 号清单中为 env 字面值 `v1-good` / `0` | Lead 将让 demo app 读取这两个 env（缺省 `compose`/`0`）；演练时用 `set env` 改值制造新 revision |
| `revisionHistoryLimit` | `market-query-svc: 10`（≥5）；`executor: 5`；`market-entry: 5` | 满足 `rollout undo to_revision=previous`；env 变更默认生成新 revision |
| Service DNS | executor 通过 `market-query-svc:9102` 访问行情服务 | 当前 runbooks 的 `http.check` 全部指向 `market-query-svc:9102` |
| `hostAliases: app → 10.0.2.1` | 已按契约在 `40-executor.yaml` 预留 | Compose 的 `app` 当前未把 8000 发布到宿主机/私网（仅 Compose 内网）；因此 executor **无法**访问 `http://app:8000/...`。现有 runbooks 不访问；如未来 runbook 需要，Lead 需给 compose `app` 增加 `10.0.2.1:8000:8000`（或改为访问 `127.0.0.1:8100` 代理等） |
| `50-networkpolicy.yaml` | 未提供（可选） | 原因见 §14；文档已说明 |
| `WEBHOOK_TOKEN` / `ADMIN_*` | 未注入 executor | 已确认 `app/executors` 不读这些变量、不调 notifier；仅 `DATABASE_URL`/`REDIS_URL` 走 Secret，其余为明文字面值 |
| `market-entry` 的 nginx 镜像 | `nginx:1.27-alpine`，`Never` | 由 prepare 在宿主机 `docker pull` 后 `save/import`；若云上 Docker Hub 镜像源拉取失败，见 §11.1 备选 |
| 密钥/密码 | 本手册与清单**不含任何真实密码/Token** | 占位符 `<MYSQL_PASSWORD>` 仅出现在说明文字；实际值只在 `.env` 与集群 Secret 中 |

## 16. 关联文档

- [M3：Runbook DSL、四眼审批与交易时段冻结](M3-RUNBOOK-APPROVAL.md) — runbook 动作定义与执行语义
- [M2：告警与状态机](M2-ALERT-ACTION.md) — 告警、事故状态与通知
- [路线图](ROADMAP.md) — M4 目标与验收
- [技术栈](TECH-STACK.md) — 组件与版本背景
