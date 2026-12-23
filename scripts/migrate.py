#!/usr/bin/env python3
"""DutyFlow 数据库迁移（M2 起）：按文件名顺序执行 sql/*.sql，并用 schema_migrations 记账。

用法（项目根目录）：
    python3 scripts/migrate.py            # 应用尚未执行的 .sql
    python3 scripts/migrate.py --status   # 只查看已应用/待执行清单

说明：
- MySQL：读取 sql/*.sql 按文件名排序执行；每条语句单独执行，成功后把文件名写入 schema_migrations。
  001_init.sql 在已有数据库上可重复执行（均为 CREATE TABLE IF NOT EXISTS），首次记账即可。
- SQLite（本地开发/测试）：直接使用 SQLAlchemy Base.metadata.create_all；不执行 MySQL 方言 SQL。
- 迁移脚本只做前向变更；回滚由部署前的备份/快照负责（M1 文档中的 mysqldump 步骤）。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SQL_DIR = ROOT / "sql"


def _load_env() -> None:
    """本地运行时读取 .env；Docker 内由 compose 注入环境变量。"""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(ROOT / ".env")


def _iter_sql_files():
    return sorted(p for p in SQL_DIR.glob("*.sql") if p.is_file())


def _split_statements(text: str):
    """把 .sql 文件切成单条语句：去 -- 行注释，按分号切分（本项目 SQL 不含存储过程/触发器）。"""
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("--"):
            continue
        lines.append(line)
    body = "\n".join(lines)
    statements = []
    for chunk in body.split(";"):
        stmt = chunk.strip()
        if stmt:
            statements.append(stmt)
    return statements


def _sqlite_migrate(database_url: str) -> int:
    from app.db import Base, engine
    import app.models  # noqa: F401  确保所有模型注册到 metadata

    Base.metadata.create_all(bind=engine)
    tables = ", ".join(sorted(Base.metadata.tables.keys()))
    print(f"[migrate] sqlite: create_all OK -> tables: {tables}")
    print("[migrate] sqlite 模式不执行 sql/*.sql（MySQL 方言）；表结构由 ORM metadata 维护。")
    return 0


def _mysql_connect(database_url: str):
    from sqlalchemy import create_engine

    engine = create_engine(database_url, pool_pre_ping=True, pool_recycle=3600)
    return engine


def _mysql_migrate(database_url: str, *, status_only: bool = False) -> int:
    from sqlalchemy import text

    engine = _mysql_connect(database_url)
    files = _iter_sql_files()
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "  version VARCHAR(128) NOT NULL,"
            "  applied_at DATETIME NOT NULL,"
            "  PRIMARY KEY (version)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
        ))
        applied = {
            row[0] for row in conn.execute(text("SELECT version FROM schema_migrations"))
        }
        pending = [p for p in files if p.name not in applied]
        if status_only:
            for p in files:
                mark = "applied" if p.name in applied else "PENDING"
                print(f"[migrate] {mark:7s} {p.name}")
            return 0
        for p in pending:
            statements = _split_statements(p.read_text(encoding="utf-8"))
            print(f"[migrate] applying {p.name} ({len(statements)} statements) ...")
            for stmt in statements:
                conn.execute(text(stmt))
            conn.execute(
                text("INSERT INTO schema_migrations (version, applied_at) VALUES (:v, UTC_TIMESTAMP())"),
                {"v": p.name},
            )
            print(f"[migrate] applied  {p.name}")
        if not pending:
            print("[migrate] nothing to do; schema is up to date.")
        for p in files:
            if p.name in applied:
                print(f"[migrate] already  {p.name}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="DutyFlow database migrations")
    parser.add_argument("--status", action="store_true", help="only list applied/pending migrations")
    args = parser.parse_args(argv)
    _load_env()
    import os

    database_url = os.getenv(
        "DATABASE_URL",
        "mysql+pymysql://dutyflow:dutyflow@127.0.0.1:3306/dutyflow?charset=utf8mb4",
    )
    if database_url.startswith("sqlite"):
        return _sqlite_migrate(database_url)
    return _mysql_migrate(database_url, status_only=args.status)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"[migrate] FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
