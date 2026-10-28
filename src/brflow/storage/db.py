from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError

from ..errors import ConfigError, StorageCorruptError

# 实测：页 1（sqlite_master b-tree 头）损坏时，任何首条语句均抛
# "database disk image is malformed"；文件首部非 SQLite 格式则抛 "file is not a database"。
# 二者归一为 StorageCorruptError；"unable to open database file"（库未 init）不属于损坏，
# 保持原异常上抛，供业务层区分"提示 init"与"提示隔离重建"。
_CORRUPTION_MARKS = ("database disk image is malformed", "file is not a database")


def _is_corruption(exc: BaseException) -> bool:
    message = str(exc)
    return any(mark in message for mark in _CORRUPTION_MARKS)


def _sqlite_connect(dbapi_conn, _record):
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    # web 服务多线程并发写（TaskManager 后台线程 + HTTP 线程池）：SQLite 写锁
    # 忙等 5s 再报错，避免瞬时锁冲突直接 OperationalError（database is locked）。
    # CLI 单线程路径行为不变（等待上限只在真正争锁时生效）。
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


def make_engine(db_url: str) -> Engine:
    if not db_url.startswith("sqlite:///"):
        raise ConfigError(
            "P0 仅支持 SQLite；MySQL 属 P2+ 依赖（未安装驱动、未声明兼容）。"
            "拒绝连接非 SQLite URL 以避免数据分裂: " + db_url
        )
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    event.listen(engine, "connect", _sqlite_connect)
    try:
        with engine.connect() as conn:  # create_engine 惰性建连 → 显式检查
            conn.execute(text("SELECT 1"))
    except DatabaseError as exc:
        # 打开失败即抛弃引擎：池内失效连接的文件句柄不关闭，Windows 下会阻止
        # init --isolate-corrupted 的改名隔离（实测 WinError 32）
        engine.dispose()
        if _is_corruption(exc):
            raise StorageCorruptError(
                "数据库文件损坏（" + str(exc) + "）。"
                "请使用 brflow init --isolate-corrupted 隔离后重建；不得静默继续。"
            ) from exc
        raise
    return engine


def check_sqlite_integrity(engine: Engine) -> None:
    with engine.connect() as conn:
        try:
            result = conn.exec_driver_sql("PRAGMA quick_check").scalar()
        except DatabaseError as exc:
            if not _is_corruption(exc):
                raise
            raise StorageCorruptError(
                "数据库完整性检查失败（" + str(exc) + "）。"
                "请使用 brflow init --isolate-corrupted 隔离后重建；不得静默继续。"
            ) from exc
    if result != "ok":
        raise StorageCorruptError(
            "数据库完整性检查失败（quick_check=" + str(result) + "）。"
            "请使用 brflow init --isolate-corrupted 隔离后重建；不得静默继续。"
        )
