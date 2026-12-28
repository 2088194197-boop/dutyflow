from typing import Generator, Optional

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


_settings = get_settings()
_connect_args = {}
_is_sqlite = _settings.database_url.startswith("sqlite")
if _is_sqlite:
    # 测试使用 SQLite 文件；TestClient 会在不同线程里访问同一个连接。
    _connect_args = {"check_same_thread": False}


def _isolation_level_for(database_url: str) -> Optional[str]:
    """MySQL 统一用 READ COMMITTED；SQLite 保持默认（由 BEGIN IMMEDIATE 串行化）。

    M4 云端事故复盘（2026-12-28）：executor worker 是常驻进程、Session 长期复用。默认
    REPEATABLE READ 下，只要一次读事务没有结束，worker 的读视图就会冻结在启动瞬间，
    之后新提交的执行请求对它永远不可见。worker 空闲轮询已显式 rollback 结束读事务；
    这里再把 MySQL 连接设为 READ COMMITTED 作兜底，保证任何长生命周期 Session 都能
    读到最新已提交数据。SQLite 不传该参数，避免影响本地 BEGIN IMMEDIATE 串行化。
    """
    if database_url.startswith("sqlite"):
        return None
    return "READ COMMITTED"


_engine_kwargs = {
    "pool_pre_ping": True,
    "pool_recycle": 3600,
    "connect_args": _connect_args,
}
_isolation_level = _isolation_level_for(_settings.database_url)
if _isolation_level:
    _engine_kwargs["isolation_level"] = _isolation_level

engine = create_engine(_settings.database_url, **_engine_kwargs)

if _is_sqlite:
    # M4 并发安全（本地/测试）：写事务串行化，避免审计链与执行器 CAS 互相踩踏。
    # MySQL 生产环境由 InnoDB 行锁 + SELECT ... FOR UPDATE 保证；SQLite 没有行锁，
    # 因此用 BEGIN IMMEDIATE 在事务开始时就拿写锁，并用 busy_timeout 排队等待。
    @event.listens_for(engine, "connect")
    def _sqlite_on_connect(dbapi_connection, connection_record):  # pragma: no cover - 驱动回调
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=15000")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()

    @event.listens_for(engine, "begin")
    def _sqlite_on_begin(conn):  # pragma: no cover - 驱动回调
        conn.exec_driver_sql("BEGIN IMMEDIATE")

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
