#!/usr/bin/env python3
"""Generate or reset the single DutyFlow console credential.

The plaintext password is never stored in the repository or in .env: only a
PBKDF2-HMAC-SHA256 hash is written. Use --write-env to update .env in place,
then restart/recreate the app container.

Examples:
    python scripts/set_admin_password.py --generate --write-env
    python scripts/set_admin_password.py --username opsadmin --write-env
    printf '%s' 'new-password' | python scripts/set_admin_password.py --password-stdin --write-env
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.auth import MIN_PASSWORD_LENGTH, hash_password, verify_password  # noqa: E402

UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
LOWER = "abcdefghijkmnopqrstuvwxyz"
DIGITS = "23456789"
ALPHABET = UPPER + LOWER + DIGITS


def generate_password(length: int = 20) -> str:
    if length < MIN_PASSWORD_LENGTH:
        length = MIN_PASSWORD_LENGTH
    while True:
        candidate = "".join(secrets.choice(ALPHABET) for _ in range(length))
        if (
            any(ch in UPPER for ch in candidate)
            and any(ch in LOWER for ch in candidate)
            and any(ch in DIGITS for ch in candidate)
        ):
            return candidate


def update_env_file(path: Path, username: str, password_hash: str) -> None:
    updates = {"ADMIN_USERNAME": username, "ADMIN_PASSWORD_HASH": password_hash}
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    output = []
    seen = set()
    for line in lines:
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if match and match.group(1) in updates:
            key = match.group(1)
            output.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            output.append(line)
    missing = [key for key in updates if key not in seen]
    if missing:
        if output and output[-1].strip():
            output.append("")
        if not any("单用户控制台登录" in line for line in output):
            output.append("# 单用户控制台登录：账号 + PBKDF2 哈希（明文密码不落盘）")
        for key in missing:
            output.append(f"{key}={updates[key]}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(output) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def read_password(args: argparse.Namespace) -> str:
    if args.generate:
        return generate_password()
    if args.password_stdin:
        line = sys.stdin.readline()
        password = line.rstrip("\r\n")
        if not password:
            raise ValueError("no password received on stdin")
        return password
    first = getpass.getpass("New admin password: ")
    second = getpass.getpass("Repeat password: ")
    if first != second:
        raise ValueError("passwords do not match")
    return first


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate or reset the DutyFlow single-operator admin credential."
    )
    parser.add_argument("--username", default=os.getenv("ADMIN_USERNAME") or "opsadmin")
    parser.add_argument("--env-file", default=str(ROOT / ".env"))
    parser.add_argument(
        "--write-env",
        action="store_true",
        help="Write ADMIN_USERNAME and ADMIN_PASSWORD_HASH into the env file.",
    )
    parser.add_argument(
        "--generate",
        action="store_true",
        help="Generate a random 20-character password and print it once.",
    )
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the new password from stdin (first line).",
    )
    args = parser.parse_args(argv)

    username = (args.username or "").strip()
    if not username or len(username) > 64:
        print("error: username must be 1-64 characters", file=sys.stderr)
        return 2
    if args.generate and args.password_stdin:
        print("error: choose either --generate or --password-stdin", file=sys.stderr)
        return 2
    try:
        password = read_password(args)
    except (ValueError, EOFError, KeyboardInterrupt) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if len(password) < MIN_PASSWORD_LENGTH:
        print(
            f"error: password must be at least {MIN_PASSWORD_LENGTH} characters",
            file=sys.stderr,
        )
        return 2
    if len(password) > 256:
        print("error: password must be at most 256 characters", file=sys.stderr)
        return 2

    encoded = hash_password(password)
    if not verify_password(password, encoded):
        print("error: internal hash self-check failed", file=sys.stderr)
        return 1

    if args.generate:
        print(f"ADMIN_USERNAME={username}")
        print(f"ADMIN_PASSWORD={password}")
        print("Save the password now; it is not written to disk.")
    print(f"ADMIN_USERNAME={username}")
    print(f"ADMIN_PASSWORD_HASH={encoded}")
    if args.write_env:
        env_path = Path(args.env_file).resolve()
        update_env_file(env_path, username, encoded)
        print(f"updated {env_path}")
        print("restart the app container to apply: docker compose up -d --force-recreate app")
    else:
        print("not written to any file (pass --write-env to update .env)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
