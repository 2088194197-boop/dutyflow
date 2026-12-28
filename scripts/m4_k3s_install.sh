#!/usr/bin/env bash
# =============================================================================
# DutyFlow M4 — k3s 单节点安装脚本（Rocky Linux 9 / root，可重复执行）
#
# 用法：
#   sudo bash scripts/m4_k3s_install.sh
#   sudo bash scripts/m4_k3s_install.sh --dry-run   # 只做预检并打印计划，不写文件/不安装
#
# 脚本做什么：
#   1. 校验 root / systemd / 磁盘 / 镜像站可达性；
#   2. 写 /etc/rancher/k3s/registries.yaml（docker.io → daocloud + 1ms 镜像源；已存在则备份合并）；
#   3. 从 rancher-mirror.rancher.cn 下载安装脚本并安装 k3s（pin 版本；默认 v1.37.4+k3s1）；
#   4. 启动参数：server --disable traefik --write-kubeconfig-mode 644 --tls-san <公网IP>；
#      （不 disable servicelb：NodePort 30080/30002 依赖 klipper-lb）
#   5. 等待 Node Ready、CoreDNS Ready；系统镜像拉取失败（国内 Docker Hub 不可达）时
#      自动尝试下载并导入 airgap 系统镜像包；
#   6. 输出 k3s --version、kubectl get nodes -o wide。
#
# 不做什么：
#   * 不修改阿里云安全组：NodePort 30080 需手工在安全组放行入方向 TCP 30080；30002 不对外。
#   * 不触碰 Docker / Compose（宿主机现有 9 服务继续运行）；不卸载任何东西。
#
# 可选环境变量（全部以 DF_ 开头，避免污染 k3s 安装器会抓取的 K3S_* / CONTAINERD_* 变量）：
#   DF_PUBLIC_IP=47.106.37.90             --tls-san 使用的公网 IP
#   DF_K3S_VERSION=v1.37.4+k3s1           k3s 版本（默认 pin；镜像站缺该版本时自动回退 stable channel）
#   DF_K3S_MIRROR_URL=https://rancher-mirror.rancher.cn
#   DF_SELINUX_RPM=auto|skip|install      SELinux=Enforcing 时是否允许安装 k3s-selinux RPM（默认 auto）
#   DF_K3S_OFFLINE_BIN=/path/to/k3s       离线 k3s 二进制（在线下载失败时的 airgap 备选）
#   DF_K3S_OFFLINE_IMAGES=/path/to/k3s-airgap-images-amd64.tar.gz  离线系统镜像包
#   DF_AUTO_AIRGAP_FALLBACK=1             CoreDNS 拉镜像失败时自动下载 airgap 镜像包（默认 1）
#   DF_SKIP_READY_WAIT=0                  1=装完不等 Ready（排障用）
#
# airgap / 代理备选（在线安装全部失败时）：
#   在有网的机器下载：
#     k3s 二进制:        https://rancher-mirror.rancher.cn/k3s/v1.37.4-k3s1/k3s
#     系统镜像包:        https://rancher-mirror.rancher.cn/k3s/v1.37.4-k3s1/k3s-airgap-images-amd64.tar.gz
#     校验:              https://rancher-mirror.rancher.cn/k3s/v1.37.4-k3s1/sha256sum-amd64.txt
#   拷到本机后执行：
#     sudo DF_K3S_OFFLINE_BIN=/path/k3s DF_K3S_OFFLINE_IMAGES=/path/k3s-airgap-images-amd64.tar.gz \
#          bash scripts/m4_k3s_install.sh
#   （仍会从 rancher-mirror 取安装脚本；若镜像站也不可达，请按 docs/M4-K3S-INSTALL.md 手工 airgap 安装。）
#
# 卸载：sudo k3s-uninstall.sh（保留 Docker/Compose 与 /opt/dutyflow；详见 docs/M4-K3S-INSTALL.md）
# =============================================================================
set -euo pipefail

# Rocky/RHEL 的 sudo 会用 secure_path 覆盖 PATH（默认不含 /usr/local/bin），而 k3s 安装器
# 把 k3s/kubectl/crictl 放在 /usr/local/bin；这里显式补回，避免 sudo 运行时出现
# `kubectl: command not found` / `k3s: command not found`。
export PATH="/usr/local/bin:/usr/local/sbin:${PATH:-/usr/sbin:/usr/bin:/sbin:/bin}"

readonly DEFAULT_K3S_VERSION="v1.37.4+k3s1"
readonly DEFAULT_MIRROR_URL="https://rancher-mirror.rancher.cn"
readonly WANT_MIRRORS="https://docker.m.daocloud.io,https://docker.1ms.run"
readonly K3S_CONFIG_DIR="/etc/rancher/k3s"
readonly REGISTRIES_FILE="${K3S_CONFIG_DIR}/registries.yaml"
readonly KUBECONFIG_FILE="${K3S_CONFIG_DIR}/k3s.yaml"

DF_PUBLIC_IP="${DF_PUBLIC_IP:-47.106.37.90}"
DF_K3S_VERSION="${DF_K3S_VERSION:-${DEFAULT_K3S_VERSION}}"
DF_K3S_MIRROR_URL="${DF_K3S_MIRROR_URL:-${DEFAULT_MIRROR_URL}}"
DF_K3S_MIRROR_URL="${DF_K3S_MIRROR_URL%/}"
DF_SELINUX_RPM="${DF_SELINUX_RPM:-auto}"
DF_K3S_OFFLINE_BIN="${DF_K3S_OFFLINE_BIN:-}"
DF_K3S_OFFLINE_IMAGES="${DF_K3S_OFFLINE_IMAGES:-}"
DF_AUTO_AIRGAP_FALLBACK="${DF_AUTO_AIRGAP_FALLBACK:-1}"
DF_SKIP_READY_WAIT="${DF_SKIP_READY_WAIT:-0}"

# 供安装器读取的 INSTALL_* 变量（不 export，由 run_installer 用 env 显式传入）
INSTALL_K3S_SKIP_SELINUX_RPM=true
INSTALL_K3S_SELINUX_WARN=true
K3S_WAS_ACTIVE=0
registries_changed=0

export KUBECONFIG="${KUBECONFIG_FILE}"

log()  { printf '[m4_k3s_install] %s\n' "$*"; }
warn() { printf '[m4_k3s_install][WARN] %s\n' "$*" >&2; }
die()  { printf '[m4_k3s_install][ERROR] %s\n' "$*" >&2; exit 1; }

# ---------- 0. 前置检查 ----------
check_root() {
  [ "$(id -u)" -eq 0 ] || die "请用 root 运行：sudo bash $0"
}

check_os() {
  [ -r /etc/os-release ] || die "无法读取 /etc/os-release"
  # shellcheck disable=SC1091
  . /etc/os-release
  log "系统: ${PRETTY_NAME:-unknown}"
  case "${ID:-}" in
    rocky|rhel|centos|almalinux|ol) ;;
    *) warn "脚本按 Rocky Linux 9 编写，当前系统 ID=${ID:-unknown}，继续执行但可能不兼容" ;;
  esac
  [ -d /run/systemd/system ] || die "未检测到 systemd：k3s 安装器依赖 systemd（本脚本不适用于容器内/WSL）"
}

check_disk() {
  local avail_kb
  avail_kb="$(df -Pk /var/lib 2>/dev/null | awk 'NR==2 {print $4}' || echo 0)"
  if [ "${avail_kb:-0}" -lt 5242880 ]; then
    warn "/var/lib 可用空间仅 $((avail_kb / 1024)) MiB（建议 ≥ 5 GiB）：k3s 二进制 + 系统镜像 + 业务镜像约需 2~3 GiB"
  else
    log "磁盘 /var/lib 可用: $((avail_kb / 1024)) MiB"
  fi
}

check_network() {
  command -v curl >/dev/null 2>&1 || die "缺少 curl（dnf install -y curl）"
  log "检查镜像站可达性: ${DF_K3S_MIRROR_URL}"
  if ! curl -fsSI --max-time 20 "${DF_K3S_MIRROR_URL}/k3s/k3s-install.sh" >/dev/null 2>&1; then
    warn "无法访问 ${DF_K3S_MIRROR_URL}/k3s/k3s-install.sh"
    die "镜像站不可达。备选：1) 检查 DNS/出网；2) 换 DF_K3S_MIRROR_URL；3) airgap：见脚本头部注释与 docs/M4-K3S-INSTALL.md 故障排查"
  fi
}

# ---------- 1. 版本解析 ----------
resolve_version() {
  if [ -n "${DF_K3S_OFFLINE_BIN}" ]; then
    [ -r "${DF_K3S_OFFLINE_BIN}" ] || die "DF_K3S_OFFLINE_BIN 不存在或不可读: ${DF_K3S_OFFLINE_BIN}"
    log "使用离线 k3s 二进制: ${DF_K3S_OFFLINE_BIN}（跳过在线下载）"
    return 0
  fi
  local ver_path stable
  ver_path="${DF_K3S_VERSION//+/-}"
  if curl -fsSI --max-time 20 "${DF_K3S_MIRROR_URL}/k3s/${ver_path}/k3s" >/dev/null 2>&1; then
    log "使用 k3s 版本: ${DF_K3S_VERSION}"
    return 0
  fi
  if [ "${DF_K3S_VERSION}" != "${DEFAULT_K3S_VERSION}" ]; then
    die "镜像站没有指定版本 ${DF_K3S_VERSION}（${DF_K3S_MIRROR_URL}/k3s/${ver_path}/k3s 不存在）。请修正 DF_K3S_VERSION（或删除该变量使用默认 ${DEFAULT_K3S_VERSION}）"
  fi
  warn "默认 pin 版本 ${DF_K3S_VERSION} 在镜像站不可用，回退到 stable channel"
  stable="$(curl -fsS --max-time 20 "${DF_K3S_MIRROR_URL}/k3s/channels/stable" 2>/dev/null || true)"
  stable="${stable//$'\r'/}"
  stable="${stable//$'\n'/}"
  [ -n "${stable}" ] || die "无法读取 ${DF_K3S_MIRROR_URL}/k3s/channels/stable；请手动指定 DF_K3S_VERSION"
  ver_path="${stable//+/-}"
  curl -fsSI --max-time 20 "${DF_K3S_MIRROR_URL}/k3s/${ver_path}/k3s" >/dev/null 2>&1 \
    || die "stable channel 指向 ${stable}，但镜像站 ${DF_K3S_MIRROR_URL}/k3s/${ver_path}/k3s 不可达"
  DF_K3S_VERSION="${stable}"
  log "使用 k3s 版本(stable): ${DF_K3S_VERSION}"
}

# ---------- 2. registries.yaml（国内镜像源） ----------
write_registries() {
  mkdir -p "${K3S_CONFIG_DIR}"
  local backup
  if [ ! -f "${REGISTRIES_FILE}" ]; then
    cat > "${REGISTRIES_FILE}" <<'EOF'
mirrors:
  docker.io:
    endpoint:
      - https://docker.m.daocloud.io
      - https://docker.1ms.run
EOF
    chmod 600 "${REGISTRIES_FILE}"
    registries_changed=1
    log "已写入 ${REGISTRIES_FILE}（docker.io → daocloud + 1ms）"
    return 0
  fi
  backup="${REGISTRIES_FILE}.bak.$(date +%Y%m%d%H%M%S)"
  cp -a "${REGISTRIES_FILE}" "${backup}"
  log "已有 registries.yaml，已备份到 ${backup}"
  if command -v python3 >/dev/null 2>&1 && python3 -c 'import yaml' >/dev/null 2>&1; then
    if python3 - "${REGISTRIES_FILE}" "${WANT_MIRRORS}" <<'PY'
import sys, yaml
path = sys.argv[1]
want = [x for x in sys.argv[2].split(',') if x]
with open(path, 'r', encoding='utf-8') as f:
    data = yaml.safe_load(f) or {}
if not isinstance(data, dict):
    raise SystemExit('registries.yaml is not a mapping')
mirrors = data.get('mirrors')
if mirrors is None:
    mirrors = {}
if not isinstance(mirrors, dict):
    raise SystemExit('mirrors is not a mapping')
docker = mirrors.get('docker.io')
if docker is None:
    docker = {}
if not isinstance(docker, dict):
    raise SystemExit('mirrors.docker.io is not a mapping')
endpoints = docker.get('endpoint') or []
if isinstance(endpoints, str):
    endpoints = [endpoints]
for item in want:
    if item not in endpoints:
        endpoints.append(item)
docker['endpoint'] = endpoints
mirrors['docker.io'] = docker
data['mirrors'] = mirrors
with open(path, 'w', encoding='utf-8') as f:
    yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False, default_flow_style=False)
PY
    then
      if cmp -s "${backup}" "${REGISTRIES_FILE}"; then
        log "registries.yaml 已包含 daocloud/1ms 镜像源，无需修改"
      else
        chmod 600 "${REGISTRIES_FILE}"
        registries_changed=1
        log "已合并镜像源到 ${REGISTRIES_FILE}（保留原有 mirrors/configs）"
      fi
      return 0
    fi
    warn "合并 registries.yaml 失败，保留原文件（备份在 ${backup}）；请手工确认 docker.io mirrors"
    return 0
  fi
  # 无 python3/PyYAML：不冒险覆盖已有配置
  if grep -q 'docker.m.daocloud.io' "${REGISTRIES_FILE}" && grep -q 'docker.1ms.run' "${REGISTRIES_FILE}"; then
    log "已有 registries.yaml 含 daocloud/1ms 镜像源，保留原文件"
  else
    warn "已有 ${REGISTRIES_FILE} 但缺少 daocloud/1ms 镜像源，且本机缺 python3/PyYAML 无法安全合并。"
    warn "请手工在 mirrors.docker.io.endpoint 中加入 https://docker.m.daocloud.io 与 https://docker.1ms.run（原文件已备份: ${backup}）"
  fi
}

# ---------- 3. SELinux 处理 ----------
selinux_setup_vars() {
  local mode
  mode="$(getenforce 2>/dev/null || echo Disabled)"
  log "SELinux: ${mode}"
  INSTALL_K3S_SKIP_SELINUX_RPM=true
  INSTALL_K3S_SELINUX_WARN=true
  if [ "${mode}" != "Enforcing" ]; then
    return 0
  fi
  if rpm -q k3s-selinux >/dev/null 2>&1; then
    log "k3s-selinux 已安装，跳过 RPM 安装"
    return 0
  fi
  case "${DF_SELINUX_RPM}" in
    skip|0|no)
      warn "SELinux=Enforcing 且未装 k3s-selinux；按 DF_SELINUX_RPM=${DF_SELINUX_RPM} 跳过。若 k3s 启动/CoreDNS 异常，请手工安装 k3s-selinux 后重跑本脚本"
      return 0
      ;;
  esac
  if curl -fsS --max-time 10 -o /dev/null "https://rpm.rancher.io/public.key" 2>/dev/null; then
    # 安装器会写 rancher-k3s-common.repo 并 dnf install k3s-selinux；失败时降级为告警（SELINUX_WARN）
    INSTALL_K3S_SKIP_SELINUX_RPM=false
    INSTALL_K3S_SELINUX_WARN=true
    log "SELinux=Enforcing 且 rpm.rancher.io 可达：允许安装器安装 k3s-selinux"
  else
    warn "SELinux=Enforcing，但 https://rpm.rancher.io 不可达（国内常见）；跳过 k3s-selinux RPM 安装。"
    warn "若 k3s 启动/CoreDNS 异常，请手工安装 k3s-selinux（见 docs/M4-K3S-INSTALL.md 故障排查）"
  fi
}

# ---------- 4. 离线 airgap 镜像包（可选） ----------
install_offline_images() {
  [ -n "${DF_K3S_OFFLINE_IMAGES}" ] || return 0
  [ -r "${DF_K3S_OFFLINE_IMAGES}" ] || die "DF_K3S_OFFLINE_IMAGES 不存在或不可读: ${DF_K3S_OFFLINE_IMAGES}"
  mkdir -p /var/lib/rancher/k3s/agent/images
  cp -f "${DF_K3S_OFFLINE_IMAGES}" /var/lib/rancher/k3s/agent/images/
  log "已放置 airgap 系统镜像包到 /var/lib/rancher/k3s/agent/images/（k3s 启动时自动导入）"
}

# ---------- 5. 执行 k3s 安装器（幂等） ----------
run_installer() {
  local tmp_installer rc exec_line
  tmp_installer="$(mktemp /tmp/k3s-install.XXXXXX.sh)"
  log "下载安装脚本: ${DF_K3S_MIRROR_URL}/k3s/k3s-install.sh"
  curl -fsSL --max-time 60 -o "${tmp_installer}" "${DF_K3S_MIRROR_URL}/k3s/k3s-install.sh" \
    || { rm -f "${tmp_installer}"; die "安装脚本下载失败：${DF_K3S_MIRROR_URL}/k3s/k3s-install.sh"; }
  exec_line="server --disable traefik --write-kubeconfig-mode 644 --tls-san ${DF_PUBLIC_IP}"
  local -a envs=(
    "INSTALL_K3S_MIRROR=cn"
    "INSTALL_K3S_MIRROR_URL=${DF_K3S_MIRROR_URL}"
    "INSTALL_K3S_EXEC=${exec_line}"
    "INSTALL_K3S_SKIP_SELINUX_RPM=${INSTALL_K3S_SKIP_SELINUX_RPM}"
    "INSTALL_K3S_SELINUX_WARN=${INSTALL_K3S_SELINUX_WARN}"
  )
  if [ -n "${DF_K3S_OFFLINE_BIN}" ]; then
    install -m 0755 "${DF_K3S_OFFLINE_BIN}" /usr/local/bin/k3s
    envs+=("INSTALL_K3S_SKIP_DOWNLOAD=true")
    log "已安装离线 k3s 二进制到 /usr/local/bin/k3s（跳过下载与 sha256 校验，请自行确认来源）"
  else
    envs+=("INSTALL_K3S_VERSION=${DF_K3S_VERSION}")
  fi
  log "执行安装器：INSTALL_K3S_EXEC='${exec_line}'"
  set +e
  env "${envs[@]}" sh "${tmp_installer}"
  rc=$?
  set -e
  rm -f "${tmp_installer}"
  return "${rc}"
}

ensure_k3s_running() {
  # 安装器在“无变更”时会跳过启动；这里确保服务处于 active
  if ! systemctl is-active --quiet k3s; then
    log "启动 k3s 服务..."
    systemctl start k3s
  fi
  if [ "${K3S_WAS_ACTIVE}" = "1" ] && [ "${registries_changed}" = "1" ]; then
    log "registries.yaml 有变更，重启 k3s 使镜像源生效..."
    systemctl restart k3s
  fi
}

wait_node_ready() {
  local i nodes
  log "等待 Node Ready（最长 180s）..."
  for i in $(seq 1 60); do
    if systemctl is-active --quiet k3s; then
      nodes="$(kubectl get nodes --no-headers 2>/dev/null || true)"
      if printf '%s\n' "${nodes}" | grep -Eq '[[:space:]]Ready([[:space:]]|$)'; then
        log "Node 已 Ready"
        return 0
      fi
    fi
    sleep 3
  done
  return 1
}

coredns_running() {
  kubectl -n kube-system get pods -l k8s-app=kube-dns --no-headers 2>/dev/null \
    | grep -Eq '[[:space:]]Running([[:space:]]|$)'
}

ensure_system_images() {
  # 等 CoreDNS Ready；超时则自动尝试 airgap 系统镜像包（国内 Docker Hub 不可达时的兜底）
  local i arch ver_path tgz sha_file expected actual
  log "等待 CoreDNS Ready（最长 90s）..."
  for i in $(seq 1 30); do
    if coredns_running; then
      log "CoreDNS 已就绪"
      return 0
    fi
    sleep 3
  done
  if [ "${DF_AUTO_AIRGAP_FALLBACK}" != "1" ]; then
    warn "CoreDNS 90s 内未 Ready；DF_AUTO_AIRGAP_FALLBACK=${DF_AUTO_AIRGAP_FALLBACK}，跳过 airgap 回退"
    return 1
  fi
  case "$(uname -m)" in
    x86_64|amd64) arch=amd64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) arch="$(uname -m)" ;;
  esac
  ver_path="${DF_K3S_VERSION//+/-}"
  tgz="/var/lib/rancher/k3s/agent/images/k3s-airgap-images-${arch}.tar.gz"
  mkdir -p "$(dirname "${tgz}")"
  warn "CoreDNS 未 Ready（系统镜像可能拉取失败），尝试 airgap 回退：${DF_K3S_MIRROR_URL}/k3s/${ver_path}/k3s-airgap-images-${arch}.tar.gz"
  if ! curl -fSL --max-time 900 -o "${tgz}" "${DF_K3S_MIRROR_URL}/k3s/${ver_path}/k3s-airgap-images-${arch}.tar.gz"; then
    rm -f "${tgz}"
    warn "airgap 镜像包下载失败；请手工处理（见 docs/M4-K3S-INSTALL.md 故障排查）"
    return 1
  fi
  sha_file="$(mktemp)"
  if curl -fsSL --max-time 30 -o "${sha_file}" "${DF_K3S_MIRROR_URL}/k3s/${ver_path}/sha256sum-${arch}.txt"; then
    expected="$(awk -v f="k3s-airgap-images-${arch}.tar.gz" '$2 == f {print $1}' "${sha_file}" | head -n1)"
    if [ -n "${expected}" ]; then
      actual="$(sha256sum "${tgz}" | awk '{print $1}')"
      if [ "${actual}" != "${expected}" ]; then
        rm -f "${tgz}" "${sha_file}"
        warn "airgap 镜像包 sha256 校验失败（期望 ${expected}，实际 ${actual}）"
        return 1
      fi
      log "airgap 镜像包 sha256 校验通过"
    fi
  fi
  rm -f "${sha_file}"
  log "导入系统镜像（k3s ctr images import）..."
  if ! k3s ctr images import "${tgz}"; then
    warn "k3s ctr images import 失败"
    return 1
  fi
  log "清理 kube-system 中未 Running 的 pod，触发重新拉取镜像..."
  kubectl -n kube-system get pods --no-headers 2>/dev/null \
    | awk '$3 != "Running" && $3 != "Completed" {print $1}' \
    | while read -r p; do kubectl -n kube-system delete pod "$p" --ignore-not-found >/dev/null 2>&1 || true; done
  for i in $(seq 1 40); do
    if coredns_running; then
      log "CoreDNS 已就绪（airgap 镜像导入后）"
      return 0
    fi
    sleep 3
  done
  warn "导入 airgap 镜像后 CoreDNS 仍未 Ready；请查看 kubectl -n kube-system get pods / describe pod"
  return 1
}

link_kubeconfig() {
  [ -f "${KUBECONFIG_FILE}" ] || { warn "未找到 ${KUBECONFIG_FILE}"; return 0; }
  mkdir -p /root/.kube
  if [ ! -e /root/.kube/config ]; then
    ln -sf "${KUBECONFIG_FILE}" /root/.kube/config
    log "已创建 /root/.kube/config → ${KUBECONFIG_FILE}（便于直接运行 kubectl）"
  elif [ ! -L /root/.kube/config ] || [ "$(readlink -f /root/.kube/config)" != "$(readlink -f "${KUBECONFIG_FILE}")" ]; then
    warn "/root/.kube/config 已存在且未指向 ${KUBECONFIG_FILE}，保留原文件；本脚本内已 export KUBECONFIG=${KUBECONFIG_FILE}"
  fi
}

print_summary() {
  log "================ k3s 安装完成 ================"
  k3s --version || true
  kubectl get nodes -o wide || true
  kubectl -n kube-system get pods -o wide || true
  log "kubeconfig: ${KUBECONFIG_FILE}（root 可直接 kubectl；非 root 请 export KUBECONFIG=${KUBECONFIG_FILE}）"
  log "下一步："
  log "  1) 阿里云安全组放行入方向 TCP 30080（0.0.0.0/0）——本脚本不会自动改安全组；不要放行 30002。"
  log "  2) sudo bash scripts/m4_k8s_prepare.sh   # 构建/导入镜像 + 创建 Secret + 部署 M4"
  log "  3) 自检：curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:30080/   # 期望 200"
  log "卸载：sudo k3s-uninstall.sh（保留 Docker/Compose 栈与 /opt/dutyflow）"
}

main() {
  case "${1:-}" in
    -h|--help)
      awk 'NR>1 && /^#/ {sub(/^# ?/,""); print; next} NR>1 {exit}' "$0"
      exit 0
      ;;
    --dry-run) DF_DRY_RUN=1 ;;
    "") ;;
    *) die "未知参数: $1（支持 --dry-run / --help）" ;;
  esac

  check_root
  check_os
  check_disk
  check_network
  resolve_version

  if [ "${DF_DRY_RUN:-0}" = "1" ]; then
    log "[dry-run] 只做预检，不写文件、不安装。计划如下："
    log "[dry-run] 版本: ${DF_K3S_VERSION}；tls-san: ${DF_PUBLIC_IP}；镜像站: ${DF_K3S_MIRROR_URL}"
    log "[dry-run] 写入 ${REGISTRIES_FILE}（已存在则备份合并）:"
    printf '%s\n' "mirrors:" "  docker.io:" "    endpoint:" "      - https://docker.m.daocloud.io" "      - https://docker.1ms.run"
    log "[dry-run] 执行：INSTALL_K3S_MIRROR=cn INSTALL_K3S_VERSION=${DF_K3S_VERSION} INSTALL_K3S_EXEC='server --disable traefik --write-kubeconfig-mode 644 --tls-san ${DF_PUBLIC_IP}' sh <mirror>/k3s-install.sh"
    log "[dry-run] 等待 Node Ready + CoreDNS Ready（失败时自动 airgap 回退）；安全组需放行 TCP 30080。"
    return 0
  fi

  if systemctl is-active --quiet k3s; then
    K3S_WAS_ACTIVE=1
  fi
  write_registries
  selinux_setup_vars
  install_offline_images

  if ! run_installer; then
    warn "k3s 安装器执行失败。常见原因：镜像站下载中断 / SELinux RPM 安装失败 / 磁盘不足。"
    warn "排查：journalctl -u k3s -n 80 --no-pager；cat /etc/systemd/system/k3s.service"
    warn "airgap 备选：下载 k3s 二进制与 k3s-airgap-images-amd64.tar.gz 后，"
    warn "  sudo DF_K3S_OFFLINE_BIN=/path/k3s DF_K3S_OFFLINE_IMAGES=/path/k3s-airgap-images-amd64.tar.gz bash scripts/m4_k3s_install.sh"
    exit 1
  fi
  ensure_k3s_running

  # 兜底：若安装器未创建 kubectl 软链，手动补建（k3s 是 multicall 二进制，可作 kubectl 用）。
  if ! command -v kubectl >/dev/null 2>&1 && [ -x /usr/local/bin/k3s ]; then
    ln -sf /usr/local/bin/k3s /usr/local/bin/kubectl
    log "已补建 /usr/local/bin/kubectl → /usr/local/bin/k3s"
  fi

  if [ "${DF_SKIP_READY_WAIT}" = "1" ]; then
    warn "DF_SKIP_READY_WAIT=1：跳过 Node/CoreDNS Ready 等待"
    link_kubeconfig
    print_summary
    return 0
  fi

  if ! wait_node_ready; then
    warn "Node 180s 内未 Ready。诊断输出："
    systemctl status k3s --no-pager -l 2>&1 | sed -n '1,25p' || true
    journalctl -u k3s -n 60 --no-pager 2>&1 || true
    kubectl get nodes -o wide 2>&1 || true
    exit 1
  fi

  if ! ensure_system_images; then
    warn "系统镜像/CoreDNS 未完全就绪；k3s 已安装，可手工处理后再继续（见 docs/M4-K3S-INSTALL.md 故障排查）"
  fi

  link_kubeconfig
  print_summary
}

main "$@"
