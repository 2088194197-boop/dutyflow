#!/usr/bin/env bash
# DutyFlow M3 部署准备（在云主机 /opt/dutyflow 或任意已启动 compose 的目录执行）：
#   1) 执行数据库迁移（001/002/003；已应用的自动跳过）；
#   2) 确保三个演示角色账号存在（oncall / approver1 / approver2），并把凭据文件拷回宿主机。
#
# 演示账号默认是固定密码：
#   - 宿主机 deploy/demo_users.txt 已存在 → 复用其中密码写入数据库（不轮换）；
#   - 不存在 → 首次随机生成 20 位密码并写入 deploy/demo_users.txt（600、已 gitignore），以后保持稳定；
#   - 需要重新随机：bash scripts/m3_prepare.sh --rotate（会覆盖宿主机凭据文件，请先 cat 备份旧值）。
#
# 用法：bash scripts/m3_prepare.sh [--rotate]
set -euo pipefail

ROTATE=0
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    -h|--help)
      echo "用法：bash scripts/m3_prepare.sh [--rotate]"
      echo "  默认复用 deploy/demo_users.txt 中的固定演示密码；--rotate 重新随机生成并覆盖。"
      exit 0
      ;;
    *) echo "[m3_prepare] 未知参数：$arg（支持 --rotate / --help）" >&2; exit 2 ;;
  esac
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ ! -f .env ]]; then
  echo "[m3_prepare] 缺少 .env，请先按 README 第 5.1 节准备 .env。" >&2
  exit 1
fi

OUT_HOST="$ROOT/deploy/demo_users.txt"
OUT_CONTAINER="/app/deploy/demo_users.txt"

echo "[m3_prepare] 1/2 执行数据库迁移 ..."
docker compose exec -T app python scripts/migrate.py

if [[ "$ROTATE" == "1" ]]; then
  echo "[m3_prepare] 2/2 重新随机生成演示账号密码（--rotate；将覆盖 deploy/demo_users.txt）..."
  docker compose exec -T app rm -f "$OUT_CONTAINER"
elif [[ -f "$OUT_HOST" ]]; then
  echo "[m3_prepare] 2/2 复用已有演示凭据 deploy/demo_users.txt（密码保持固定，不轮换）..."
  docker compose exec -T app mkdir -p /app/deploy
  docker compose cp deploy/demo_users.txt "app:$OUT_CONTAINER"
else
  echo "[m3_prepare] 2/2 首次生成演示账号密码（oncall / approver1 / approver2；随机 20 位，写入 deploy/demo_users.txt）..."
  docker compose exec -T app rm -f "$OUT_CONTAINER"
fi
docker compose exec -T app python scripts/seed_users.py --demo --out "$OUT_CONTAINER" --no-print
mkdir -p deploy
docker compose cp "app:$OUT_CONTAINER" deploy/demo_users.txt
chmod 600 deploy/demo_users.txt

echo "[m3_prepare] 完成。"
echo "[m3_prepare] 演示账号：oncall（值班员）、approver1 / approver2（审批人）；明文密码已写入 deploy/demo_users.txt（600 权限、已 gitignore），可用 'cat deploy/demo_users.txt' 查看。"
echo "[m3_prepare] 再次执行本脚本会复用同一组密码，不会轮换；如需轮换：bash scripts/m3_prepare.sh --rotate。"
echo "[m3_prepare] 下一步：python3 scripts/smoke_m3.py（交互输入管理员密码）；可用 --demo-users deploy/demo_users.txt 显式指定凭据文件。"
