#!/usr/bin/env bash
# DutyFlow 演示数据重置（在云主机 /opt/dutyflow 宿主机执行，仓库根目录）：
#   默认：清空演示业务数据与审计链（保留账号）→ 重建 3 个演示事故（A 已恢复 / B 待处置 / C 处理中）。
#   --clean-only：只清空（等价于 docker compose exec app python scripts/reset_demo.py --yes）。
#   --seed-only ：只造数（等价于 python3 scripts/demo_seed.py；要求演示库为空）。
#   危险操作仅作用于演示/测试环境；请勿在真实生产台账上执行清空。
#
# 用法：bash scripts/demo_reset.sh --yes [--clean-only|--seed-only] [--skip-silence]
set -euo pipefail
export PATH="/usr/local/bin:/usr/local/sbin:${PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

YES=0
MODE="all"
SKIP_SILENCE=0

usage() {
  cat <<'EOF'
用法：bash scripts/demo_reset.sh --yes [--clean-only|--seed-only] [--skip-silence]

  --yes           确认执行清空（--clean-only 或默认模式必需；清空后审计链归零、浏览器需重新登录）
  --clean-only    只清空业务表/审计链/自增/Redis/RabbitMQ/演示服务延迟，不重建演示事故
  --seed-only     只重建演示基线（A 已恢复 / B 待处置 / C 处理中），不清空；要求演示库为空
  --skip-silence  透传给 demo_seed.py：不创建 Alertmanager 临时静默（默认会创建 6 分钟静默，避免真实告警多建事故）
  -h, --help      显示本帮助

示例：
  bash scripts/demo_reset.sh --yes                 # 清空 + 造数（一键回到演示基线）
  bash scripts/demo_reset.sh --yes --clean-only    # 只清空（例如重建前/备份恢复演练后）
  bash scripts/demo_reset.sh --seed-only           # 只造数（演示库已清空时）
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --yes) YES=1 ;;
    --clean-only) MODE="clean" ;;
    --seed-only) MODE="seed" ;;
    --skip-silence) SKIP_SILENCE=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[demo_reset] 未知参数：$1（支持 --yes / --clean-only / --seed-only / --skip-silence / --help）" >&2; exit 2 ;;
  esac
  shift
done

if [[ "$MODE" == "clean" && "$SKIP_SILENCE" == "1" ]]; then
  echo "[demo_reset] --skip-silence 只用于造数，不能与 --clean-only 同用。" >&2
  exit 2
fi

if [[ ! -f .env ]]; then
  echo "[demo_reset] 缺少 .env：请在仓库根目录（/opt/dutyflow）执行，并确认已按 README『快速开始』准备 .env。" >&2
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "[demo_reset] 未找到 docker，请确认在云主机上执行。" >&2
  exit 1
fi

if [[ "$MODE" != "seed" && "$YES" != "1" ]]; then
  echo "[demo_reset] 这是破坏性操作：会清空事故、处置计划、审计链、Redis 去重/会话键与演示服务延迟（保留用户账号）。" >&2
  echo "[demo_reset] 确认请加 --yes；只读帮助：bash scripts/demo_reset.sh --help" >&2
  exit 2
fi

if ! docker compose ps --status running --services 2>/dev/null | grep -qx "app"; then
  echo "[demo_reset] app 容器未运行；请先 docker compose up -d 并确认 http://127.0.0.1:8080/healthz 正常。" >&2
  exit 1
fi

if [[ "$MODE" != "seed" ]]; then
  echo "[demo_reset] 步骤 1/2：清空演示业务数据、审计链、Redis 键、RabbitMQ 队列与演示服务延迟（保留用户账号）..."
  docker compose exec -T app python scripts/reset_demo.py --yes
fi

if [[ "$MODE" != "clean" ]]; then
  echo
  echo "[demo_reset] 步骤 2/2：重建演示基线（需要管理员密码；将临时静默告警并短暂切换 K8s 版本）..."
  SEED_ARGS=()
  if [[ "$SKIP_SILENCE" == "1" ]]; then SEED_ARGS+=("--skip-silence"); fi
  python3 scripts/demo_seed.py "${SEED_ARGS[@]}"
fi

echo
echo "[demo_reset] 完成。"
if [[ "$MODE" != "clean" ]]; then
  echo "[demo_reset] 控制台：http://<本机公网IP>:8080/  或  http://127.0.0.1:8080/（本机端口转发时）"
  echo "[demo_reset] 演示入口：http://<本机公网IP>:30080/（应返回 v1-good JSON）"
  echo "[demo_reset] 演示账号：oncall / approver1 / approver2；密码见 deploy/demo_users.txt（cat deploy/demo_users.txt）"
  echo "[demo_reset] 重置后可用 smoke_m5.py 验证回放/复盘/证据包；说明见 README『运维与重置工具』"
else
  echo "[demo_reset] 已清空，未造数；需要演示数据时执行：bash scripts/demo_reset.sh --yes（或 --seed-only）。"
fi

echo "[demo_reset] 再次重置：bash scripts/demo_reset.sh --yes"
