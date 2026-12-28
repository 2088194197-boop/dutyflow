#!/usr/bin/env bash
# =============================================================================
# DutyFlow M4 — 云上 K8s 部署准备脚本（在 /opt/dutyflow 以 root 执行，可重复执行）
#
# 用法：
#   cd /opt/dutyflow && sudo bash scripts/m4_k8s_prepare.sh
#
# 前置：
#   1) 已执行 scripts/m4_k3s_install.sh（k3s 运行中、Node Ready、kubeconfig 在 /etc/rancher/k3s/k3s.yaml）；
#   2) /opt/dutyflow/.env 含 MYSQL_PASSWORD（与 Compose 的 mysql 一致）与 DUTYFLOW_DATA_BIND=10.0.2.1；
#   3) Compose 的 mysql/redis 已绑定到 10.0.2.1（DUTYFLOW_DATA_BIND=10.0.2.1，由 Lead 改 docker-compose.yml）；
#   4) 代码已包含 M4：app/executors/（worker、nginx_reloader、k8s、nginx、locks）与 requirements.txt 的 kubernetes 包。
#
# 脚本做什么（幂等）：
#   1) 构建/准备三个本地镜像：dutyflow-app:local、dutyflow-market-query-svc:local、nginx:1.27-alpine；
#   2) docker save | k3s ctr images import - 导入 k3s containerd，并校验镜像已存在；
#   3) 从 .env 生成 Secret dutyflow-runtime（DATABASE_URL / REDIS_URL 指向 10.0.2.1），不进 git；
#   4) 按依赖顺序 apply deploy/k8s/（先 namespace → Secret → RBAC → market-query-svc Service → 其余）；
#      若本次 build/import 使本地镜像 ID 变化，对 apply 前已存在的 Deployment 执行 rollout restart
#      （同 tag :local + imagePullPolicy: Never 的旧 Pod 不会自动切到新导入的镜像；首次部署无需重启）；
#   5) 等待三个 Deployment rollout；打印 pods/svc/deploy；
#   6) 自检：30080/ 返回 200（normal 模式）、30002/healthz 返回 200、RBAC can-i 十条、executor 到 10.0.2.1 数据面连通性；
#      任一失败则退出码非 0。
#
# 不做什么：不改 docker-compose.yml、不重启现有 Compose 栈、不改安全组、不写 git。
# 镜像构建使用独立 tag（:local），不会替换/影响 Compose 正在使用的 dutyflow-app:latest 等镜像。
#
# 可选环境变量：
#   DF_SKIP_BUILD=1        跳过 docker build / pull（直接复用已有本地镜像，适合只改 secret/manifest 时）
#   DF_SKIP_IMPORT_CHECK=1 跳过镜像内 executor 模块导入预检
#   DF_POD_DATA_HOST=10.0.2.1  pod 访问宿主机 mysql/redis 的地址（默认 10.0.2.1）
#   DF_KUBECONFIG=/etc/rancher/k3s/k3s.yaml
#
# 安全：脚本不打印任何密码/Secret 值；Secret 仅由 kubectl create secret 写入集群，不落盘到仓库。
# =============================================================================
set -euo pipefail

# Rocky/RHEL 的 sudo 会用 secure_path 覆盖 PATH（默认不含 /usr/local/bin），而 k3s 安装器
# 把 k3s/kubectl 放在 /usr/local/bin；这里显式补回，保证 `sudo bash scripts/m4_k8s_prepare.sh`
# 能直接找到 k3s/kubectl。
export PATH="/usr/local/bin:/usr/local/sbin:${PATH:-/usr/sbin:/usr/bin:/sbin:/bin}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

KUBECONFIG_FILE="${DF_KUBECONFIG:-/etc/rancher/k3s/k3s.yaml}"
export KUBECONFIG="${KUBECONFIG_FILE}"
POD_DATA_HOST="${DF_POD_DATA_HOST:-10.0.2.1}"
NAMESPACE="dutyflow"
IMAGES_APP="dutyflow-app:local"
IMAGES_MQ="dutyflow-market-query-svc:local"
IMAGE_NGINX="nginx:1.27-alpine"

FAILURES=0
PASSES=0
IMAGES_CHANGED=0
SECRET_CHANGED=0
log()  { printf '[m4_k8s_prepare] %s\n' "$*"; }
warn() { printf '[m4_k8s_prepare][WARN] %s\n' "$*" >&2; }
die()  { printf '[m4_k8s_prepare][ERROR] %s\n' "$*" >&2; exit 1; }
pass() { PASSES=$((PASSES + 1)); log "PASS  $*"; }
fail() { FAILURES=$((FAILURES + 1)); warn "FAIL  $*"; }

# ---------- 0. 前置检查 ----------
check_prereqs() {
  [ "$(id -u)" -eq 0 ] || die "请用 root 运行：sudo bash scripts/m4_k8s_prepare.sh"
  [ -f "${ROOT}/deploy/k8s/00-namespace.yaml" ] || die "未找到 deploy/k8s/*.yaml（请确认在 /opt/dutyflow 仓库根目录执行）"
  [ -f "${ROOT}/.env" ] || die "未找到 ${ROOT}/.env（需含 MYSQL_PASSWORD 等；不要在仓库里提交 .env）"
  command -v docker >/dev/null 2>&1 || die "未找到 docker"
  if ! command -v kubectl >/dev/null 2>&1 && [ -x /usr/local/bin/k3s ]; then
    ln -sf /usr/local/bin/k3s /usr/local/bin/kubectl
  fi
  command -v k3s >/dev/null 2>&1 || die "未找到 k3s：请先执行 sudo bash scripts/m4_k3s_install.sh"
  command -v kubectl >/dev/null 2>&1 || die "未找到 kubectl（k3s 安装器会创建 /usr/local/bin/kubectl；请确认 /usr/local/bin 在 PATH）"
  [ -f "${KUBECONFIG_FILE}" ] || die "未找到 kubeconfig ${KUBECONFIG_FILE}：请先执行 sudo bash scripts/m4_k3s_install.sh"
  kubectl get nodes >/dev/null 2>&1 || die "kubectl 无法访问集群（k3s 未启动？）：请先执行 sudo bash scripts/m4_k3s_install.sh"
  log "集群节点："
  kubectl get nodes -o wide || true
}

# ---------- 1. 读取 .env（不 source，避免 $ 展开/命令执行） ----------
env_get() {
  local key="$1" line val
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "${ROOT}/.env" 2>/dev/null | tail -n1 || true)"
  [ -n "${line}" ] || return 0
  val="${line#*=}"
  val="${val%$'\r'}"
  case "${val}" in
    \"*\") val="${val#\"}"; val="${val%\"}" ;;
    \'*\') val="${val#\'}"; val="${val%\'}" ;;
  esac
  printf '%s' "${val}"
}

urlencode() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"
  else
    case "$1" in
      *[!A-Za-z0-9._~-]*) die "MYSQL_PASSWORD 含特殊字符且本机缺 python3，无法 URL 编码；请改用仅字母数字的密码" ;;
      *) printf '%s' "$1" ;;
    esac
  fi
}

build_runtime_urls() {
  DB_USER="$(env_get MYSQL_USER)"; DB_USER="${DB_USER:-dutyflow}"
  DB_NAME="$(env_get MYSQL_DATABASE)"; DB_NAME="${DB_NAME:-dutyflow}"
  local pw pw_enc redis_url data_bind
  pw="$(env_get MYSQL_PASSWORD)"
  [ -n "${pw}" ] || die "${ROOT}/.env 缺少 MYSQL_PASSWORD（必须与 Compose 的 mysql 密码一致，仅字母数字）"
  pw_enc="$(urlencode "${pw}")"
  DATABASE_URL="mysql+pymysql://${DB_USER}:${pw_enc}@${POD_DATA_HOST}:3306/${DB_NAME}?charset=utf8mb4"
  redis_url="$(env_get REDIS_URL)"
  if [ -z "${redis_url}" ]; then
    redis_url="redis://${POD_DATA_HOST}:6379/0"
  else
    # 把 Compose 视角的主机名（redis / 127.0.0.1 / localhost）改写成 pod 可达的宿主机地址
    redis_url="$(printf '%s' "${redis_url}" | sed -E "s#^(redis://)([^/@]+@)?(redis|127\.0\.0\.1|localhost)(:[0-9]+)?#\1\2${POD_DATA_HOST}:6379#")"
  fi
  REDIS_URL="${redis_url}"
  data_bind="$(env_get DUTYFLOW_DATA_BIND)"
  if [ "${data_bind}" != "${POD_DATA_HOST}" ] && [ "${data_bind}" != "0.0.0.0" ]; then
    warn ".env 中 DUTYFLOW_DATA_BIND=${data_bind:-<未设置>}（期望 ${POD_DATA_HOST}）：若 Compose 的 mysql/redis 仍只绑 127.0.0.1，executor pod 将无法连接 ${POD_DATA_HOST}:3306/6379"
    warn "修复：在 .env 设置 DUTYFLOW_DATA_BIND=${POD_DATA_HOST}，确认 docker-compose.yml 已改为 \${DUTYFLOW_DATA_BIND:-127.0.0.1}:3306:3306 / :6379:6379，再 docker compose up -d mysql redis"
  fi
  log "运行时地址：DATABASE_URL → ${POD_DATA_HOST}:3306/${DB_NAME}（用户 ${DB_USER}，密码已隐藏）；REDIS_URL → ${REDIS_URL}"
}

# ---------- 2. 构建镜像 ----------
build_images() {
  if [ "${DF_SKIP_BUILD:-0}" = "1" ]; then
    log "DF_SKIP_BUILD=1：跳过镜像构建/拉取，复用本地已有镜像（不检测镜像变化；如需加载新镜像请手动 kubectl rollout restart deploy/<name>）"
    return 0
  fi
  # 记录构建前的本地镜像 ID：构建后若 ID 变化，apply 后对「已存在」的 Deployment 执行 rollout restart，
  # 否则同 tag（:local）且 imagePullPolicy: Never 的旧 Pod 不会自动切到新导入的镜像。
  local old_app old_mq old_nginx new_app new_mq new_nginx
  old_app="$(docker image inspect -f '{{.Id}}' "${IMAGES_APP}" 2>/dev/null || true)"
  old_mq="$(docker image inspect -f '{{.Id}}' "${IMAGES_MQ}" 2>/dev/null || true)"
  old_nginx="$(docker image inspect -f '{{.Id}}' "${IMAGE_NGINX}" 2>/dev/null || true)"
  log "[1/3] 准备 nginx:1.27-alpine ..."
  if docker image inspect "${IMAGE_NGINX}" >/dev/null 2>&1; then
    log "${IMAGE_NGINX} 本地已存在，跳过 docker pull"
  else
    log "docker pull ${IMAGE_NGINX}（走 /etc/docker/daemon.json registry-mirrors）..."
    docker pull "${IMAGE_NGINX}" || die "docker pull ${IMAGE_NGINX} 失败：检查 /etc/docker/daemon.json registry-mirrors 与网络"
  fi
  log "[2/3] 构建 ${IMAGES_MQ} ..."
  docker build -t "${IMAGES_MQ}" demo/market-query-svc
  log "[3/3] 构建 ${IMAGES_APP}（含 app/executors 与 kubernetes 包）..."
  docker build -t "${IMAGES_APP}" .
  new_app="$(docker image inspect -f '{{.Id}}' "${IMAGES_APP}" 2>/dev/null || true)"
  new_mq="$(docker image inspect -f '{{.Id}}' "${IMAGES_MQ}" 2>/dev/null || true)"
  new_nginx="$(docker image inspect -f '{{.Id}}' "${IMAGE_NGINX}" 2>/dev/null || true)"
  # 仅在「构建前本地已存在同名镜像且 ID 改变」时记为变化；首次构建不触发多余重启。
  if [ -n "${old_app}" ] && [ "${old_app}" != "${new_app}" ]; then IMAGES_CHANGED=1; fi
  if [ -n "${old_mq}" ] && [ "${old_mq}" != "${new_mq}" ]; then IMAGES_CHANGED=1; fi
  if [ -n "${old_nginx}" ] && [ "${old_nginx}" != "${new_nginx}" ]; then IMAGES_CHANGED=1; fi
  if [ "${IMAGES_CHANGED}" = "1" ]; then
    log "本地镜像内容有变化（dutyflow-app / dutyflow-market-query-svc / nginx 至少一个 ID 改变）：apply 后将对已运行的 Deployment 执行 rollout restart 以加载新镜像"
  fi
  if [ "${DF_SKIP_IMPORT_CHECK:-0}" = "1" ]; then
    log "DF_SKIP_IMPORT_CHECK=1：跳过镜像内模块导入预检"
    return 0
  fi
  log "预检 ${IMAGES_APP} 内 executor 模块与 kubernetes 包 ..."
  if ! docker run --rm --entrypoint python "${IMAGES_APP}" -c "import kubernetes, app.executors.worker, app.executors.nginx_reloader" >/dev/null 2>&1; then
    warn "镜像内导入预检失败，详细输出："
    docker run --rm --entrypoint python "${IMAGES_APP}" -c "import kubernetes, app.executors.worker, app.executors.nginx_reloader" 2>&1 || true
    die "${IMAGES_APP} 缺少 app/executors 或 kubernetes 包：确认 M4 代码已提交到工作区、requirements.txt 含 kubernetes>=29,<33 后重跑"
  fi
  log "镜像预检通过：kubernetes、app.executors.worker、app.executors.nginx_reloader 均可导入"
}

# ---------- 3. 导入 k3s containerd ----------
import_images() {
  log "docker save 三个镜像 → k3s ctr images import -（约 300~600MB，需 1~3 分钟）..."
  docker save "${IMAGE_NGINX}" "${IMAGES_MQ}" "${IMAGES_APP}" | k3s ctr images import - \
    || die "镜像导入失败（docker save | k3s ctr images import -）；可重跑本脚本"
  local imported img missing=0
  imported="$(k3s ctr images ls -q 2>/dev/null || true)"
  for img in "docker.io/library/nginx:1.27-alpine" "docker.io/library/dutyflow-market-query-svc:local" "docker.io/library/dutyflow-app:local"; do
    if printf '%s\n' "${imported}" | grep -qx "${img}"; then
      log "已导入 k3s containerd: ${img}"
    else
      warn "未在 k3s containerd 找到镜像: ${img}"
      missing=1
    fi
  done
  [ "${missing}" -eq 0 ] || die "镜像导入不完整：请检查 docker save | k3s ctr images import -（k3s ctr images ls -q）"
}

# ---------- 4. 创建/更新 Secret dutyflow-runtime ----------
apply_secret() {
  local old_db old_redis secret_changed=0
  old_db="$(kubectl -n "${NAMESPACE}" get secret dutyflow-runtime -o jsonpath='{.data.DATABASE_URL}' 2>/dev/null | base64 -d 2>/dev/null || true)"
  old_redis="$(kubectl -n "${NAMESPACE}" get secret dutyflow-runtime -o jsonpath='{.data.REDIS_URL}' 2>/dev/null | base64 -d 2>/dev/null || true)"
  if [ "${old_db}" != "${DATABASE_URL}" ] || [ "${old_redis}" != "${REDIS_URL}" ]; then
    secret_changed=1
  fi
  kubectl -n "${NAMESPACE}" create secret generic dutyflow-runtime \
    --from-literal=DATABASE_URL="${DATABASE_URL}" \
    --from-literal=REDIS_URL="${REDIS_URL}" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  log "Secret dutyflow-runtime 已创建/更新（DATABASE_URL、REDIS_URL；值不落盘、不打印）"
  SECRET_CHANGED="${secret_changed}"
}

# ---------- 5. 应用 manifests ----------
apply_manifests() {
  # apply 前记录哪些 Deployment 已存在：只有「已存在」的才需要因镜像/Secret 变化而重启；
  # 首次部署由 apply 直接用新镜像/新 Secret 创建 Pod。
  local had_mq=0 had_entry=0 had_exec=0
  kubectl -n "${NAMESPACE}" get deploy market-query-svc >/dev/null 2>&1 && had_mq=1 || true
  kubectl -n "${NAMESPACE}" get deploy market-entry >/dev/null 2>&1 && had_entry=1 || true
  kubectl -n "${NAMESPACE}" get deploy executor >/dev/null 2>&1 && had_exec=1 || true
  log "apply 00-namespace.yaml ..."
  kubectl apply -f deploy/k8s/00-namespace.yaml
  apply_secret
  log "apply 10-rbac.yaml ..."
  kubectl apply -f deploy/k8s/10-rbac.yaml
  # 先建 market-query-svc（含 Service）：market-entry 的 nginx 启动时按服务名解析 upstream，
  # 若 Service 尚不存在，nginx 会因 host not found 退出并 CrashLoop，直到 Service 出现。
  log "apply 30-market-query-svc.yaml（先于 market-entry 建 Service）..."
  kubectl apply -f deploy/k8s/30-market-query-svc.yaml
  log "apply deploy/k8s/ 其余资源（20-market-entry、40-executor 等）..."
  kubectl apply -f deploy/k8s/
  if [ "${IMAGES_CHANGED}" = "1" ]; then
    if [ "${had_mq}" = "1" ]; then
      log "镜像有变化，滚动重启 deploy/market-query-svc 以加载新镜像 ..."
      kubectl -n "${NAMESPACE}" rollout restart deploy/market-query-svc
    fi
    if [ "${had_entry}" = "1" ]; then
      log "镜像有变化，滚动重启 deploy/market-entry 以加载新镜像（nginx / reloader）..."
      kubectl -n "${NAMESPACE}" rollout restart deploy/market-entry
    fi
    if [ "${had_exec}" = "1" ]; then
      log "镜像有变化，滚动重启 deploy/executor 以加载新镜像 ..."
      kubectl -n "${NAMESPACE}" rollout restart deploy/executor
    fi
  fi
  # 若 executor 已因镜像变化重启过，则无需为 Secret 再重启一次（新 Pod 会同时加载新 Secret）。
  if [ "${SECRET_CHANGED}" = "1" ] && [ "${had_exec}" = "1" ] && [ "${IMAGES_CHANGED}" != "1" ]; then
    log "Secret 内容有变化，滚动重启 executor 以加载新的 DATABASE_URL/REDIS_URL ..."
    kubectl -n "${NAMESPACE}" rollout restart deploy/executor
  fi
}

# ---------- 6. 等待 rollout ----------
wait_rollout() {
  local deployment="$1" timeout="${2:-120s}"
  log "等待 rollout: deploy/${deployment}（timeout=${timeout}）..."
  if kubectl -n "${NAMESPACE}" rollout status "deploy/${deployment}" --timeout="${timeout}"; then
    pass "rollout deploy/${deployment}"
  else
    fail "rollout deploy/${deployment} 超时/失败"
    kubectl -n "${NAMESPACE}" get pods -l "app=${deployment}" -o wide 2>&1 || true
    kubectl -n "${NAMESPACE}" describe pods -l "app=${deployment}" 2>&1 | tail -n 30 || true
    kubectl -n "${NAMESPACE}" logs "deploy/${deployment}" --tail=40 2>&1 || true
  fi
}

# ---------- 7. 自检 ----------
http_code() {
  local url="$1"
  curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "${url}" 2>/dev/null || true
}

check_http_entry() {
  # rollout 刚结束时 NodePort/Endpoints 可能尚未同步，短暂重试避免瞬时 000/503 误报。
  local code="" attempt
  for attempt in 1 2 3 4 5; do
    code="$(http_code 'http://127.0.0.1:30080/')"
    [ "${code}" = "200" ] && break
    sleep 2
  done
  if [ "${code}" = "200" ]; then
    pass "行情入口 normal 模式: GET http://127.0.0.1:30080/ → HTTP ${code}"
  else
    fail "行情入口 GET http://127.0.0.1:30080/ → HTTP ${code:-<无响应>}（期望 200；检查 market-entry/nginx 与 market-query-svc）"
    warn "诊断："
    kubectl -n "${NAMESPACE}" get pods -o wide 2>&1 || true
    kubectl -n "${NAMESPACE}" logs deploy/market-entry -c nginx --tail=20 2>&1 || true
    kubectl -n "${NAMESPACE}" logs deploy/market-entry -c reloader --tail=20 2>&1 || true
    local alt; alt="$(http_code 'http://10.0.2.1:30080/')"
    warn "备用探测 http://10.0.2.1:30080/ → HTTP ${alt:-<无响应>}（若 10.0.2.1 通而 127.0.0.1 不通，检查本机防火墙/iptables 对本机回环 NodePort 的限制）"
  fi
}

check_http_health() {
  local code="" body attempt
  for attempt in 1 2 3 4 5; do
    code="$(http_code 'http://127.0.0.1:30002/healthz')"
    [ "${code}" = "200" ] && break
    sleep 2
  done
  body="$(curl -sS --max-time 10 'http://127.0.0.1:30002/healthz' 2>/dev/null | head -c 160 || true)"
  if [ "${code}" = "200" ]; then
    pass "行情服务健康检查: GET http://127.0.0.1:30002/healthz → HTTP 200 body=${body}"
  else
    fail "行情服务 GET http://127.0.0.1:30002/healthz → HTTP ${code:-<无响应>}（期望 200）"
  fi
}

check_rbac() {
  # can-i 语法（kubectl 1.30+）：kubectl auth can-i VERB [TYPE | TYPE/NAME | NONRESOURCEURL]；
  # resourceNames 限制用 TYPE/NAME 形式验证（如 configmaps/market-entry-conf），没有 --resource-name 选项；
  # 子资源用 --subresource=exec，不能用 TYPE/NAME（否则会被当成资源名）。
  # 统一取最后一行：kubectl 若在 stdout 打出 Warning 等前缀行，不影响 yes/no 判定。
  local out
  out="$(kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor patch deployments -n dutyflow 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  if [ "${out}" = "yes" ]; then pass "RBAC: executor patch deployments -n dutyflow → yes"; else fail "RBAC: executor patch deployments -n dutyflow → ${out:-<空>}（期望 yes）"; fi
  out="$(kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor get secrets -n dutyflow 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  if [ "${out}" = "no" ]; then pass "RBAC: executor get secrets -n dutyflow → no"; else fail "RBAC: executor get secrets -n dutyflow → ${out:-<空>}（期望 no）"; fi
  out="$(kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor patch deployments -n default 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  if [ "${out}" = "no" ]; then pass "RBAC: executor patch deployments -n default → no"; else fail "RBAC: executor patch deployments -n default → ${out:-<空>}（期望 no）"; fi
  out="$(kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor get deployments -n kube-system 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  if [ "${out}" = "no" ]; then pass "RBAC: executor get deployments -n kube-system → no（无跨 namespace 权限）"; else fail "RBAC: executor get deployments -n kube-system → ${out:-<空>}（期望 no）"; fi
  out="$(kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor patch configmaps/market-entry-conf -n dutyflow 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  if [ "${out}" = "yes" ]; then pass "RBAC: executor patch configmaps/market-entry-conf -n dutyflow → yes"; else fail "RBAC: executor patch configmaps/market-entry-conf -n dutyflow → ${out:-<空>}（期望 yes）"; fi
  out="$(kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor patch configmaps/other-conf -n dutyflow 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  if [ "${out}" = "no" ]; then pass "RBAC: executor patch configmaps/other-conf -n dutyflow → no（resourceNames 限制生效）"; else fail "RBAC: executor patch configmaps/other-conf -n dutyflow → ${out:-<空>}（期望 no）"; fi
  out="$(kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor delete pods -n dutyflow 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  if [ "${out}" = "no" ]; then pass "RBAC: executor delete pods -n dutyflow → no"; else fail "RBAC: executor delete pods -n dutyflow → ${out:-<空>}（期望 no）"; fi
  out="$(kubectl auth can-i --as=system:serviceaccount:dutyflow:dutyflow-executor create pods --subresource=exec -n dutyflow 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  if [ "${out}" = "no" ]; then pass "RBAC: executor create pods --subresource=exec -n dutyflow → no"; else fail "RBAC: executor create pods --subresource=exec -n dutyflow → ${out:-<空>}（期望 no）"; fi
  out="$(kubectl auth can-i --as=system:serviceaccount:dutyflow:market-entry get configmaps/market-entry-conf -n dutyflow 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  if [ "${out}" = "yes" ]; then pass "RBAC: market-entry get configmaps/market-entry-conf -n dutyflow → yes"; else fail "RBAC: market-entry get configmaps/market-entry-conf -n dutyflow → ${out:-<空>}（期望 yes）"; fi
  out="$(kubectl auth can-i --as=system:serviceaccount:dutyflow:market-entry patch configmaps/market-entry-conf -n dutyflow 2>/dev/null | tr -d '\r' | tail -n 1 || true)"
  if [ "${out}" = "no" ]; then pass "RBAC: market-entry patch configmaps/market-entry-conf -n dutyflow → no"; else fail "RBAC: market-entry patch configmaps/market-entry-conf -n dutyflow → ${out:-<空>}（期望 no）"; fi
}

check_data_plane() {
  # 从 executor pod 内探测宿主机 10.0.2.1 的 mysql/redis 端口（验证 Compose 绑定 + Secret 地址可用）
  sleep 3
  local phase restarts out
  phase="$(kubectl -n "${NAMESPACE}" get pods -l app=executor -o jsonpath='{.items[0].status.phase}' 2>/dev/null || true)"
  restarts="$(kubectl -n "${NAMESPACE}" get pods -l app=executor -o jsonpath='{.items[0].status.containerStatuses[0].restartCount}' 2>/dev/null || true)"
  if [ "${phase}" != "Running" ]; then
    fail "executor pod 状态为 ${phase:-unknown}（期望 Running）；最近日志："
    kubectl -n "${NAMESPACE}" logs deploy/executor --tail=40 2>&1 || true
  elif [ "${restarts:-0}" != "0" ]; then
    warn "executor 已重启 ${restarts} 次；最近日志："
    kubectl -n "${NAMESPACE}" logs deploy/executor --tail=30 2>&1 || true
  fi
  out="$(kubectl -n "${NAMESPACE}" exec deploy/executor -- python -c "import socket; socket.create_connection(('${POD_DATA_HOST}', 3306), 3).close(); socket.create_connection(('${POD_DATA_HOST}', 6379), 3).close(); print('data-plane-ok')" 2>&1 | tr -d '\r' || true)"
  if printf '%s' "${out}" | grep -q 'data-plane-ok'; then
    pass "executor → ${POD_DATA_HOST}:3306（MySQL）与 :6379（Redis）连通"
  else
    fail "executor 无法连接 ${POD_DATA_HOST}:3306/6379：${out:-<无输出>}"
    warn "修复：1) .env 设 DUTYFLOW_DATA_BIND=${POD_DATA_HOST}；2) 确认 docker-compose.yml 的 mysql/redis 端口绑定为 \${DUTYFLOW_DATA_BIND:-127.0.0.1}:3306:3306 与 :6379:6379；3) docker compose up -d mysql redis；4) ss -lntp | grep -E '3306|6379' 应看到 ${POD_DATA_HOST}"
  fi
}

print_summary() {
  echo
  log "================ M4 部署结果 ================"
  log "Namespace: ${NAMESPACE}"
  kubectl -n "${NAMESPACE}" get pods,svc,deploy -o wide || true
  echo
  log "自检汇总: PASS=${PASSES} FAIL=${FAILURES}"
  log "访问入口（需安全组放行入方向 TCP 30080）：http://47.106.37.90:30080/"
  log "本机入口: http://127.0.0.1:30080/ ；行情服务本机探测: http://127.0.0.1:30002/healthz（30002 不对外）"
  log "维护页自检（手工，可选）：kubectl -n dutyflow patch configmap market-entry-conf --type merge -p '{\"data\":{\"mode\":\"maintenance\"}}'；"
  log "  curl -sS -o /dev/null -w '%{http_code}\\n' http://127.0.0.1:30080/   # 期望 503；恢复：patch 回 normal"
  log "如 30080 本机不通但集群内正常：确认阿里云安全组已放行 TCP 30080（0.0.0.0/0）后重试。"
  if [ "${FAILURES}" -gt 0 ]; then
    warn "存在 ${FAILURES} 项自检失败，请按上面 FAIL/诊断输出处理；修复后可直接重跑本脚本（幂等）。"
  fi
}

main() {
  case "${1:-}" in
    -h|--help)
      awk 'NR>1 && /^#/ {sub(/^# ?/,""); print; next} NR>1 {exit}' "$0"
      exit 0
      ;;
    "") ;;
    *) die "未知参数: $1（支持 --help）" ;;
  esac

  log "项目目录: ${ROOT}"
  check_prereqs
  build_runtime_urls
  build_images
  import_images
  apply_manifests

  wait_rollout market-query-svc 120s
  wait_rollout market-entry 120s
  wait_rollout executor 120s

  # 即使某个 rollout 失败也继续跑其余自检，便于一次看全问题
  check_http_entry
  check_http_health
  check_rbac
  check_data_plane

  print_summary
  [ "${FAILURES}" -eq 0 ] || exit 1
}

main "$@"
