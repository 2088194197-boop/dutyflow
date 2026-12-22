"""初始化本地 SQLite 开发库。

生产/Compose 环境的 MySQL 表结构由 sql/001_init.sql 在容器首次启动时创建，
不需要运行本脚本。仅在 Windows 本地无 Docker、用 SQLite 跑通界面和 API 时使用：

    set DATABASE_URL=sqlite:///./dev.db
    set DEDUPE_BACKEND=memory
    .venv\\Scripts\\python.exe scripts\\init_db.py
"""
import sys
from pathlib import Path

# 直接 `python scripts/init_db.py` 时 sys.path[0] 是 scripts/，需要把项目根加入。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import models  # noqa: E402,F401  确保模型已注册到 Base.metadata
from app.db import Base, engine  # noqa: E402


def main() -> None:
    Base.metadata.create_all(bind=engine)
    print(f"database initialized: {engine.url}")


if __name__ == "__main__":
    main()
