#!/usr/bin/env bash
# DutyFlow MySQL 逻辑备份（在云主机 /opt/dutyflow 宿主机执行，仓库根目录）：
#   - 通过 docker compose exec 调用 mysqldump（--single-transaction，不锁业务表）；
#   - 默认输出到 /opt/dutyflow-backup/dutyflow-<TAG>-<YYYYMMDD-HHMMSS>.sql（标签默认 manual，可用 --out-dir/--tag 覆盖）；
#   - 写完后校验：非空、包含 "Dump completed"、表数量、SHA-256，并 chmod 600；
#   - 不包含 .env 中的任何密码；备份文件含业务数据与审计链，请勿提交仓库或公开分享。
#
# 用法：bash scripts/backup_mysql.sh [--out-dir DIR] [--tag TAG]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

OUT_DIR="${DUTYFLOW_BACKUP_DIR:-/opt/dutyflow-backup}"
TAG="manual"
MIN_TABLES=12

usage() {
  cat <<'EOF'
用法：bash scripts/backup_mysql.sh [--out-dir DIR] [--tag TAG]

  --out-dir DIR   备份输出目录（默认 /opt/dutyflow-backup，可用 DUTYFLOW_BACKUP_DIR 覆盖）
  --tag TAG       文件名标签（默认 manual；恢复前自动备份用 pre-restore）
  -h, --help      显示本帮助

示例：
  bash scripts/backup_mysql.sh
  bash scripts/backup_mysql.sh --out-dir /opt/dutyflow-backup
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --out-dir) OUT_DIR="${2:-}"; shift 2 ;;
    --tag) TAG="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[backup_mysql] 未知参数：$1（支持 --out-dir / --tag / --help）" >&2; exit 2 ;;
  esac
done

if [[ -z "$OUT_DIR" || -z "$TAG" ]]; then
  echo "[backup_mysql] --out-dir 与 --tag 不能为空。" >&2
  exit 2
fi

if [[ ! -f .env ]]; then
  echo "[backup_mysql] 缺少 .env：请在仓库根目录（/opt/dutyflow）执行。" >&2
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "[backup_mysql] 未找到 docker，请确认在云主机上执行。" >&2
  exit 1
fi

if ! docker compose ps --status running --services 2>/dev/null | grep -qx "mysql"; then
  echo "[backup_mysql] mysql 容器未运行；请先 docker compose up -d。" >&2
  exit 1
fi

if ! mkdir -p "$OUT_DIR" 2>/dev/null || [[ ! -w "$OUT_DIR" ]]; then
  echo "[backup_mysql] 无法写入备份目录：$OUT_DIR（权限不足？请用 --out-dir 指定可写目录，或以 root 执行）。" >&2
  exit 1
fi
TS="$(date +%Y%m%d-%H%M%S)"
OUT="$OUT_DIR/dutyflow-${TAG}-${TS}.sql"
ERR_FILE="$(mktemp)"
trap 'rm -f "$ERR_FILE"' EXIT

echo "[backup_mysql] 开始导出：dutyflow -> $OUT"
if ! docker compose exec -T mysql sh -c 'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --default-character-set=utf8mb4 dutyflow' > "$OUT" 2> "$ERR_FILE"; then
  echo "[backup_mysql] mysqldump 失败：" >&2
  cat "$ERR_FILE" >&2 || true
  rm -f "$OUT"
  exit 1
fi

BYTES="$(wc -c < "$OUT" | tr -d ' ')"
if [[ "${BYTES:-0}" -lt 1024 ]]; then
  echo "[backup_mysql] 备份文件过小（${BYTES:-0} 字节），判定失败；已保留文件供排查：$OUT" >&2
  exit 1
fi
if ! tail -n 8 "$OUT" | grep -q "Dump completed"; then
  echo "[backup_mysql] 备份缺少 \"Dump completed\" 结尾，可能被截断；已保留文件供排查：$OUT" >&2
  exit 1
fi

CHMOD_OK=1
chmod 600 "$OUT" 2>/dev/null || CHMOD_OK=0
TABLES="$(grep -c '^CREATE TABLE' "$OUT" || true)"
if [[ "${TABLES:-0}" -lt "$MIN_TABLES" ]]; then
  echo "[backup_mysql] 警告：备份中仅识别到 ${TABLES:-0} 张表（预期 >= $MIN_TABLES）；请确认 dump 完整。" >&2
fi

if command -v sha256sum >/dev/null 2>&1; then
  SHA="$(sha256sum "$OUT" | awk '{print $1}')"
elif command -v shasum >/dev/null 2>&1; then
  SHA="$(shasum -a 256 "$OUT" | awk '{print $1}')"
else
  SHA="(无 sha256 工具)"
fi

echo "[backup_mysql] 完成：$OUT"
echo "[backup_mysql] 大小：${BYTES} 字节；表数量：${TABLES:-0}；SHA-256：${SHA}"
echo "[backup_mysql] 权限：$([[ "$CHMOD_OK" == "1" ]] && echo "600 ✓" || echo "未修改（请手动 chmod 600）")"
echo "[backup_mysql] 恢复演练：bash scripts/restore_mysql.sh \"$OUT\" --yes（先阅读 README『运维与重置工具』）"
