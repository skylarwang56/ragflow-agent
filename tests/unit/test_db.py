import pytest

from brflow.errors import ConfigError, StorageCorruptError
from brflow.storage.db import make_engine


def test_mysql_url_rejected_explicitly(settings):
    with pytest.raises(ConfigError, match="P2\\+"):
        make_engine("mysql+pymysql://user:pw@localhost/brflow")


def test_sqlite_engine_connects_and_fk_on(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 测试自备目录；make_engine 不得静默建库
    engine = make_engine(f"sqlite:///{settings.data_root / 't.sqlite3'}")
    with engine.connect() as conn:
        v = conn.exec_driver_sql("PRAGMA foreign_keys").scalar()
        assert v == 1
        r = conn.exec_driver_sql("SELECT 1").scalar()
        assert r == 1


def test_quick_check_detects_corruption(settings, tmp_path):
    import sqlite3

    p = settings.data_root / "broken.sqlite3"
    settings.data_root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE x(a)")
    conn.commit()
    conn.close()
    data = bytearray(p.read_bytes())
    data[100:108] = b"XXXXXXXX"  # 破坏页 1（sqlite_master b-tree 头）
    p.write_bytes(bytes(data))
    from brflow.storage.db import check_sqlite_integrity

    # 实测：页 1 损坏时 make_engine 的连接检查（SELECT 1）与 quick_check 本身都会抛
    # DatabaseError；存储层应把损坏归一为 StorageCorruptError（明确失败并提示隔离），
    # 不允许静默继续。两阶段任一抛出即满足契约。
    with pytest.raises(StorageCorruptError):
        engine = make_engine(f"sqlite:///{p.as_posix()}")
        check_sqlite_integrity(engine)
