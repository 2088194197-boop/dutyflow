#!/usr/bin/env bash
# DutyFlow M2 部署前准备：把 .env 里的 WEBHOOK_TOKEN 同步给 Alertmanager。
# 用法（在项目根目录，云主机 /opt/dutyflow）：  bash scripts/m2_prepare.sh
# 说明：Alertmanager 从只读挂载的 /etc/alertmanager/webhook_token 读取 Bearer 凭据；
#       该文件包含真实 token，已被 .gitignore 忽略，权限 600，不要提交、不要发到聊天/截图。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ROOT}/.env"
TARGET_DIR="${ROOT}/deploy/alertmanager"
TARGET_FILE="${TARGET_DIR}/webhook_token"

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "[m2_prepare] ERROR: ${ENV_FILE} 不存在；请先按 docs/DAY1.md 创建 .env" >&2
  exit 1
fi

# 读取 .env 中最后一个 WEBHOOK_TOKEN=...，去掉 CR 与首尾引号/空白。
TOKEN="$(grep -E '^[[:space:]]*WEBHOOK_TOKEN[[:space:]]*=' "${ENV_FILE}" | tail -n 1 | cut -d= -f2- | tr -d '\r' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^["\x27]//' -e 's/["\x27]$//')"

if [[ -z "${TOKEN}" ]]; then
  echo "[m2_prepare] ERROR: .env 中 WEBHOOK_TOKEN 为空；请先生成随机 token（如 openssl rand -hex 16）" >&2
  exit 1
fi

case "${TOKEN}" in
  dev-webhook-token|dev-webhook-token-local|change-me*|changeme*)
    echo "[m2_prepare] ERROR: WEBHOOK_TOKEN 仍是开发/占位值，拒绝写入 Alertmanager 凭据；请改成随机值" >&2
    exit 1
    ;;
esac

if [[ "${#TOKEN}" -lt 16 ]]; then
  echo "[m2_prepare] WARN: WEBHOOK_TOKEN 长度 ${#TOKEN} < 16，建议用 openssl rand -hex 16 生成更强 token" >&2
fi

mkdir -p "${TARGET_DIR}"
umask 077
printf '%s' "${TOKEN}" > "${TARGET_FILE}"
chmod 600 "${TARGET_FILE}"

echo "[m2_prepare] OK: 已写入 ${TARGET_FILE}（$(wc -c < "${TARGET_FILE}" | tr -d ' ') 字节, 权限 600）"
echo "[m2_prepare] 提醒：修改 .env 的 WEBHOOK_TOKEN 后需重新执行本脚本，并 docker compose up -d --force-recreate app alertmanager"
