#!/usr/bin/env bash
# DutyFlow MySQL 恢复（备份/恢复演练用；在云主机 /opt/dutyflow 宿主机执行，仓库根目录）：
#   流程：校验备份文件 →（默认）先做一份恢复前安全备份 → 停止 app/notifier → 导入 SQL
#         → 清理 Redis 告警去重键 dutyflow:alertgroup:* → 启动 app/notifier → 重启 nginx → 健康检查。
#   注意：恢复会覆盖当前数据库内容；会话/去重键按「恢复后数据库」对齐；演练请先阅读 docs/M6-DEMO-PLAYBOOK.md 第 4 节。
#
# 用法：bash scripts/restore_mysql.sh <备份文件.sql> --yes [--no-safety-backup]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

FILE=""
YES=0
SAFETY=1

usage() {
  cat <<'EOF'
用法：bash scripts/restore_mysql.sh <备份文件.sql> --yes [--no-safety-backup]

  <备份文件.sql>       backup_mysql.sh 生成的 dump 文件路径
  --yes               确认覆盖当前数据库（必需）
  --no-safety-backup  跳过恢复前自动备份（默认会先备份到 /opt/dutyflow-backup，tag=pre-restore）
  -h, --help          显示本帮助

示例：
  bash scripts/restore_mysql.sh /opt/dutyflow-backup/dutyflow-m6-20261229-110000.sql --yes
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --yes) YES=1 ;;
    --no-safety-backup) SAFETY=0 ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "[restore_mysql] 未知参数：$1（支持 --yes / --no-safety-backup / --help）" >&2; exit 2 ;;
    *)
      if [[ -n "$FILE" ]]; then
        echo "[restore_mysql] 只能指定一个备份文件（已指定：$FILE，又收到：$1）。" >&2
        exit 2
      fi
      FILE="$1" ;;
  esac
  shift
done

if [[ -z "$FILE" ]]; then
  echo "[restore_mysql] 缺少备份文件参数。用法：bash scripts/restore_mysql.sh <备份文件.sql> --yes" >&2
  exit 2
fi
if [[ ! -f "$FILE" || ! -r "$FILE" ]]; then
  echo "[restore_mysql] 备份文件不存在或不可读：$FILE" >&2
  exit 2
fi
if [[ "$YES" != "1" ]]; then
  echo "[restore_mysql] 恢复会覆盖当前数据库（事故、处置计划、审计链、复盘、导出记录等）；确认请加 --yes。" >&2
  exit 2
fi
if [[ ! -f .env ]]; then
  echo "[restore_mysql] 缺少 .env：请在仓库根目录（/opt/dutyflow）执行。" >&2
  exit 1
fi
if ! command -v docker >/dev/null 2>&1; then
  echo "[restore_mysql] 未找到 docker，请确认在云主机上执行。" >&2
  exit 1
fi
if ! docker compose ps --status running --services 2>/dev/null | grep -qx "mysql"; then
  echo "[restore_mysql] mysql 容器未运行；请先 docker compose up -d。" >&2
  exit 1
fi

if ! tail -n 10 "$FILE" | grep -q "Dump completed"; then
  echo "[restore_mysql] 备份文件缺少 \"Dump completed\" 结尾，可能不完整；拒绝导入：$FILE" >&2
  exit 1
fi
TABLES="$(grep -c '^CREATE TABLE' "$FILE" || true)"
echo "[restore_mysql] 备份文件：$FILE（$(wc -c < "$FILE" | tr -d ' ') 字节，${TABLES:-0} 张表）"

if [[ "$SAFETY" == "1" ]]; then
  echo "[restore_mysql] 步骤 1/6：恢复前安全备份（tag=pre-restore）..."
  if ! bash "$ROOT/scripts/backup_mysql.sh" --tag pre-restore; then
    echo "[restore_mysql] 恢复前安全备份失败，已中止；如确认无需安全备份可加 --no-safety-backup。" >&2
    exit 1
  fi
else
  echo "[restore_mysql] 按 --no-safety-backup 跳过恢复前安全备份。"
fi

echo "[restore_mysql] 步骤 2/6：停止 app / notifier（避免导入期间写入与半连接）..."
docker compose stop app notifier

ERR_FILE="$(mktemp)"
trap 'rm -f "$ERR_FILE"' EXIT
echo "[restore_mysql] 步骤 3/6：导入 SQL 到 MySQL（dutyflow）..."
if ! docker compose exec -T mysql sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" --default-character-set=utf8mb4 dutyflow' < "$FILE" 2> "$ERR_FILE"; then
  echo "[restore_mysql] 导入失败，错误输出：" >&2
  cat "$ERR_FILE" >&2 || true
  echo "[restore_mysql] 正在重新启动 app / notifier（数据库可能处于部分导入状态，请用安全备份恢复）..." >&2
  docker compose up -d app notifier >/dev/null 2>&1 || true
  exit 1
fi

echo "[restore_mysql] 步骤 4/6：核对恢复后的基础计数..."
COUNTS="$(docker compose exec -T mysql sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" -N -B dutyflow -e "SELECT COUNT(*) FROM incidents; SELECT COUNT(*) FROM audit_logs;"' 2>/dev/null | tr -d '\r' || true)"
INCIDENTS="$(printf '%s\n' "$COUNTS" | sed -n '1p')"
AUDIT="$(printf '%s\n' "$COUNTS" | sed -n '2p')"
if [[ -z "$INCIDENTS" || -z "$AUDIT" ]]; then
  echo "[restore_mysql] 警告：未能读取恢复后的 incidents/audit_logs 计数；请手动检查。" >&2
else
  echo "[restore_mysql] 恢复后：incidents=${INCIDENTS} 条，audit_logs=${AUDIT} 条。"
fi

echo "[restore_mysql] 步骤 5/6：清理 Redis 告警去重键（dutyflow:alertgroup:*，与恢复后的数据库对齐）..."
docker compose exec -T redis sh -c 'redis-cli --scan --pattern "dutyflow:alertgroup:*" | while read -r k; do redis-cli del "$k" >/dev/null; done' >/dev/null 2>&1 || echo "[restore_mysql] 警告：清理 Redis 去重键失败（不影响本次恢复，可手动 redis-cli 清理）。" >&2

echo "[restore_mysql] 步骤 6/6：启动 app / notifier，重启 nginx（刷新 upstream），等待健康检查..."
docker compose up -d app notifier
docker compose restart nginx >/dev/null
HEALTH_OK=0
for _ in $(seq 1 30); do
  if curl -fsS --max-time 3 http://127.0.0.1:8080/healthz >/dev/null 2>&1; then HEALTH_OK=1; break; fi
  sleep 2
done
if [[ "$HEALTH_OK" != "1" ]]; then
  echo "[restore_mysql] 恢复后健康检查未通过（http://127.0.0.1:8080/healthz）；请查看：docker compose logs --tail=80 app" >&2
  exit 1
fi
echo "[restore_mysql] healthz：$(curl -fsS --max-time 3 http://127.0.0.1:8080/healthz)"
if READY="$(curl -fsS --max-time 5 http://127.0.0.1:8080/readyz 2>/dev/null)"; then
  echo "[restore_mysql] readyz ：$READY"
else
  echo "[restore_mysql] 警告：readyz 未通过；请查看：docker compose logs --tail=80 app" >&2
  exit 1
fi

echo
echo "[restore_mysql] 完成：已从 $FILE 恢复。"
echo "[restore_mysql] 提示：1) 若备份早于当前代码版本，请补跑迁移：docker compose exec app python scripts/migrate.py"
echo "[restore_mysql]       2) 打开控制台核对事故数、回放台账与「整链校验」；重新登录一次以确保会话/角色正常。"
echo "[restore_mysql]       3) 如要把台账重置为演示基线：bash scripts/demo_reset.sh --yes（注意会再次清空）。"
