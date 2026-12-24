#!/usr/bin/env python3
"""创建/重置 DutyFlow 控制台角色账号（M3）。

用法（项目根目录）：
    # 演示环境：一次生成三个角色账号（随机 20 位密码），写入 deploy/demo_users.txt
    docker compose exec app python scripts/seed_users.py --demo

    # 单个账号：指定用户名/角色/显示名；密码从标准输入读（推荐，避免进 shell 历史）
    docker compose exec -T app python scripts/seed_users.py --username alice --role approver \
        --display-name "审批人 A" --password-stdin

    # 查看已有账号（不显示哈希/密码）
    docker compose exec app python scripts/seed_users.py --list

说明：
- 环境管理员 opsadmin 来自 .env 的 ADMIN_USERNAME/ADMIN_PASSWORD_HASH，不写 users 表；本脚本管理的是数据库角色账号。
- 同名账号再次执行 = 重置密码/角色/显示名；已有会话因密码指纹变化而立即失效（见 app/services/users.py）。
- --demo 每次执行都会轮换三个演示账号的密码；deploy/demo_users.txt 已被 .gitignore 忽略，请勿提交。
"""
from __future__ import annotations

import argparse
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.auth import MIN_PASSWORD_LENGTH  # noqa: E402
from app.models import User  # noqa: E402
from app.services.users import (  # noqa: E402
    ALLOWED_ROLES,
    ROLE_LABELS,
    create_user,
    get_db_user,
)

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
DEMO_USERS = (
    ("oncall", "requester", "一线值班"),
    ("approver1", "approver", "审批人 A"),
    ("approver2", "approver", "审批人 B"),
)
DEFAULT_OUT = ROOT / "deploy" / "demo_users.txt"


def generate_password(length: int = 20) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def _read_stdin_password() -> str:
    line = sys.stdin.readline()
    if not line:
        raise SystemExit("[seed_users] 没有从标准输入读到密码。")
    return line.rstrip("\r\n")


def _write_demo_file(path: Path, password_by_user: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# DutyFlow M3 演示账号（由 scripts/seed_users.py --demo 生成）",
        "# 仅用于本地/演示环境；请勿提交到 Git，演示结束可删除本文件。",
        "# 格式：用户名=密码（角色见 README / docs/M3-RUNBOOK-APPROVAL.md）",
    ]
    for username, _role, _display in DEMO_USERS:
        lines.append(f"{username}={password_by_user[username]}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _print_users(rows) -> None:
    if not rows:
        print("[seed_users] 当前没有数据库角色账号（只有 ADMIN_* 环境管理员可用）。")
        return
    print(f"{'USERNAME':<16} {'ROLE':<12} {'ACTIVE':<7} DISPLAY_NAME")
    for user in rows:
        print(
            f"{user.username:<16} {user.role:<12} {('yes' if user.is_active else 'no'):<7} "
            f"{user.display_name or '-'}"
        )


def _open_session():
    from app.db import SessionLocal

    return SessionLocal()


def run_demo(args) -> int:
    db = _open_session()
    try:
        rows = []
        password_by_user = {}
        for username, role, display in DEMO_USERS:
            password = generate_password()
            password_by_user[username] = password
            user = create_user(db, username=username, password=password, role=role, display_name=display)
            rows.append(user)
        db.commit()
        out_path = Path(args.out).resolve() if args.out else DEFAULT_OUT
        _write_demo_file(out_path, password_by_user)
        print("[seed_users] 已创建/重置 3 个演示账号：")
        for (username, role, display), user in zip(DEMO_USERS, rows):
            if args.no_print:
                print(f"  - {username:<10} {ROLE_LABELS.get(role, role):<4} {display:<6} 密码: (已写入凭据文件)")
            else:
                print(f"  - {username:<10} {ROLE_LABELS.get(role, role):<4} {display:<6} 密码: {password_by_user[username]}")
        print(f"[seed_users] 凭据已写入 {out_path}（权限 600，已 gitignore）。")
        print("[seed_users] 提示：每次执行 --demo 都会轮换密码；演示结束后可删除该文件，或直接忽略。")
        return 0
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        print(f"[seed_users] FAILED: {exc}", file=sys.stderr)
        print("[seed_users] 提示：请先执行迁移（docker compose exec app python scripts/migrate.py），并确认 .env/DATABASE_URL 正确。", file=sys.stderr)
        return 1
    finally:
        db.close()


def run_single(args) -> int:
    if not args.username:
        print("[seed_users] --username 必填。", file=sys.stderr)
        return 2
    if not args.role:
        print("[seed_users] --role 必填（requester / approver / admin）。", file=sys.stderr)
        return 2
    if args.role not in ALLOWED_ROLES:
        print(f"[seed_users] --role 必须是 {' / '.join(ALLOWED_ROLES)}。", file=sys.stderr)
        return 2
    username = args.username.strip()
    if args.password_stdin:
        password = _read_stdin_password()
        print("[seed_users] 已从标准输入读取密码（不回显）。")
    else:
        password = generate_password()
        print(f"[seed_users] 未指定 --password-stdin，已生成随机密码: {password}")
    if len(password) < MIN_PASSWORD_LENGTH:
        print(f"[seed_users] 密码至少 {MIN_PASSWORD_LENGTH} 位。", file=sys.stderr)
        return 2
    db = _open_session()
    try:
        user = create_user(
            db,
            username=username,
            password=password,
            role=args.role,
            display_name=(args.display_name or "").strip() or username,
        )
        db.commit()
        print(
            f"[seed_users] 已创建/重置账号 {user.username}（{ROLE_LABELS.get(user.role, user.role)}，"
            f"显示名 {user.display_name or '-'}）。"
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        print(f"[seed_users] FAILED: {exc}", file=sys.stderr)
        print("[seed_users] 提示：请先执行迁移（docker compose exec app python scripts/migrate.py），并确认 .env/DATABASE_URL 正确。", file=sys.stderr)
        return 1
    finally:
        db.close()


def run_list() -> int:
    db = _open_session()
    try:
        rows = db.query(User).order_by(User.id.asc()).all()
        _print_users(rows)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[seed_users] FAILED: {exc}", file=sys.stderr)
        print("[seed_users] 提示：请先执行迁移（docker compose exec app python scripts/migrate.py）。", file=sys.stderr)
        return 1
    finally:
        db.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="DutyFlow 控制台角色账号管理（M3）")
    parser.add_argument("--demo", action="store_true", help="创建/重置三个演示账号（oncall/approver1/approver2），随机密码写入 --out")
    parser.add_argument("--username", help="单个账号的用户名（1..64，无空白）")
    parser.add_argument("--role", choices=ALLOWED_ROLES, help="角色：requester 值班员 / approver 审批人 / admin 管理员")
    parser.add_argument("--display-name", default="", help="显示名（默认同用户名）")
    parser.add_argument("--password-stdin", action="store_true", help="从标准输入读取一行作为密码（推荐；不落 shell 历史）")
    parser.add_argument("--list", action="store_true", help="列出数据库角色账号")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help=f"--demo 凭据输出文件（默认 {DEFAULT_OUT}）")
    parser.add_argument("--no-print", action="store_true", help="--demo 时不在终端打印密码（只写文件）")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.list:
        return run_list()
    if args.demo:
        return run_demo(args)
    if args.username:
        return run_single(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
