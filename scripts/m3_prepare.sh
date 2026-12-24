#!/usr/bin/env bash
# DutyFlow M3 部署准备（在云主机 /opt/dutyflow 或任意已启动 compose 的目录执行）：
#   1) 执行数据库迁移（001/002/003；已应用的自动跳过）；
#   2) 生成/轮换三个演示角色账号（oncall / approver1 / approver2），并把凭据文件拷回宿主机。
# 用法：bash scripts/m3_prepare.sh
# 注意：--demo 每次都会轮换演示账号密码；需要固定密码时请用 scripts/seed_users.py 的单账号模式。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ ! -f .env ]]; then
  echo "[m3_prepare] 缺少 .env，请先按 README 第 5.1 节准备 .env。" >&2
  exit 1
fi

echo "[m3_prepare] 1/2 执行数据库迁移 ..."
docker compose exec -T app python scripts/migrate.py

echo "[m3_prepare] 2/2 生成演示角色账号（oncall / approver1 / approver2）..."
docker compose exec -T app python scripts/seed_users.py --demo --out /app/deploy/demo_users.txt --no-print
mkdir -p deploy
docker compose cp app:/app/deploy/demo_users.txt deploy/demo_users.txt
chmod 600 deploy/demo_users.txt

echo "[m3_prepare] 完成。"
echo "[m3_prepare] 演示账号明文密码已写入 deploy/demo_users.txt（600 权限、已 gitignore），可用 'cat deploy/demo_users.txt' 查看。"
echo "[m3_prepare] 下一步：python3 scripts/smoke_m3.py（交互输入管理员密码）；可用 --demo-users deploy/demo_users.txt 显式指定凭据文件。"
