import os
from pathlib import Path

import pytest

TEST_DB = Path(__file__).resolve().parent / "test_dutyflow.db"
TEST_USERNAME = "opsadmin"
TEST_PASSWORD = "dutyflow-test-pass-123"

# 必须在导入 app.* 之前设置：app.config 在导入时读取环境变量，app.db 在导入时创建 engine。
for suffix in ("", "-wal", "-shm"):
    candidate = Path(str(TEST_DB) + suffix)
    if candidate.exists():
        candidate.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB.as_posix()}"
os.environ["DEDUPE_BACKEND"] = "memory"
os.environ["WEBHOOK_TOKEN"] = "test-token"
os.environ["APP_ENV"] = "test"
os.environ["MESSAGING_BACKEND"] = "memory"
os.environ["LOCK_BACKEND"] = "memory"

# 单用户登录：测试用 100k 次 PBKDF2（生产 600k）以缩短用例时间。
from app.auth import hash_password  # noqa: E402

os.environ["ADMIN_USERNAME"] = TEST_USERNAME
os.environ["ADMIN_PASSWORD_HASH"] = hash_password(TEST_PASSWORD, iterations=100_000)
os.environ["SESSION_BACKEND"] = "memory"
os.environ["SESSION_TTL_SECONDS"] = "3600"
os.environ["COOKIE_SECURE"] = "false"

from fastapi.testclient import TestClient  # noqa: E402

from app.db import Base, engine  # noqa: E402
from app.dedupe import reset_dedupe_store  # noqa: E402
from app.executors.base import reset_executors  # noqa: E402
from app.executors.locks import reset_lock_store  # noqa: E402
from app.main import app  # noqa: E402
from app.messaging import get_event_publisher, reset_event_publisher  # noqa: E402
from app.sessions import reset_session_store  # noqa: E402


@pytest.fixture(autouse=True)
def clean_database():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    reset_dedupe_store()
    reset_session_store()
    reset_event_publisher()
    reset_lock_store()
    reset_executors()
    yield
    # Windows 下 SQLAlchemy 连接池仍持有 SQLite 文件句柄，不能在 teardown 直接 unlink；
    # 下一个用例的 setup 会重新 drop_all/create_all，因此这里只清表、去重与会话 store。
    Base.metadata.drop_all(bind=engine)
    reset_dedupe_store()
    reset_session_store()
    reset_event_publisher()
    reset_lock_store()
    reset_executors()


@pytest.fixture
def events():
    """M2: in-memory event publisher; yields the list of published events."""
    return get_event_publisher().events


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def credentials():
    return {"username": TEST_USERNAME, "password": TEST_PASSWORD}


@pytest.fixture
def login(client):
    """Log in through the real form endpoint; returns the no-redirect response."""

    def _login(
        username: str = TEST_USERNAME,
        password: str = TEST_PASSWORD,
        next_path: str | None = None,
    ):
        data = {"username": username, "password": password}
        if next_path is not None:
            data["next"] = next_path
        return client.post("/login", data=data, follow_redirects=False)

    return _login


@pytest.fixture
def auth_client(client, login):
    response = login()
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/"
    assert "dutyflow_session" in response.cookies
    return client
