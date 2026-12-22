import os
from pathlib import Path

import pytest

TEST_DB = Path(__file__).resolve().parent / "test_dutyflow.db"

# 必须在导入 app.* 之前设置：app.config 在导入时读取环境变量，app.db 在导入时创建 engine。
for suffix in ("", "-wal", "-shm"):
    candidate = Path(str(TEST_DB) + suffix)
    if candidate.exists():
        candidate.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB.as_posix()}"
os.environ["DEDUPE_BACKEND"] = "memory"
os.environ["WEBHOOK_TOKEN"] = "test-token"
os.environ["APP_ENV"] = "test"

from fastapi.testclient import TestClient  # noqa: E402

from app.db import Base, engine  # noqa: E402
from app.dedupe import reset_dedupe_store  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(autouse=True)
def clean_database():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    reset_dedupe_store()
    yield
    # Windows 下 SQLAlchemy 连接池仍持有 SQLite 文件句柄，不能在 teardown 直接 unlink；
    # 下一个用例的 setup 会重新 drop_all/create_all，因此这里只清表与去重 store。
    Base.metadata.drop_all(bind=engine)
    reset_dedupe_store()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
