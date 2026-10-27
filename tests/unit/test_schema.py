import pytest
import sqlalchemy as sa

from brflow.storage.db import make_engine
from brflow.storage.schema import head_revision, upgrade_to_head, current_revision


@pytest.fixture()
def engine(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 测试自备目录；make_engine 不得静默建库
    return make_engine(f"sqlite:///{settings.data_root / 's.sqlite3'}")


def test_upgrade_creates_all_tables_and_revision(engine):
    upgrade_to_head(engine)
    # 动态取 head（F3）：迁移链增长（0002…）不改本断言
    assert current_revision(engine) == head_revision()
    names = set(sa.inspect(engine).get_table_names())
    for t in ("knowledge_objects", "object_versions", "flow_steps", "assets",
              "vision_understandings", "build_tasks", "review_records", "findings",
              "audit_events", "export_snapshots", "export_attempts",
              "imported_documents", "adapter_calls"):
        assert t in names, t


def test_flow_position_unique(engine):
    upgrade_to_head(engine)
    with engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO knowledge_objects VALUES ('obj_p1','process',1)"))
        conn.execute(sa.text("INSERT INTO knowledge_objects VALUES ('obj_s1','step',1)"))
        conn.execute(sa.text("INSERT INTO knowledge_objects VALUES ('obj_s2','step',1)"))
        ins = "INSERT INTO flow_steps (flow_object_id,flow_version,step_object_id,step_version,position,conditions) VALUES ('obj_p1',1,?,1,?,?)"
        # SQLAlchemy 2.x 的 text() 不接受位置参数元组 → qmark 占位走 exec_driver_sql；
        # conditions 为 NOT NULL（表定义权威），原生 SQL 需显式给 '{}'
        conn.exec_driver_sql(ins, ("obj_s1", 1, "{}"))
        conn.exec_driver_sql(ins, ("obj_s1", 2, "{}"))     # 同一步骤不同位置 → 允许
        with pytest.raises(sa.exc.IntegrityError):
            conn.exec_driver_sql(ins, ("obj_s2", 1, "{}"))  # 不同步骤同位置 → 拒绝


def test_audit_events_append_only_triggers(engine):
    upgrade_to_head(engine)
    ins = ("INSERT INTO audit_events (event_id,ts,actor,action,entity_type,entity_id,details,prev_hash,hash) "
           "VALUES ('e1','2026-10-23T00:00:00Z','alice','task_create','task','task_1','{}','GENESIS','h1')")
    with engine.begin() as conn:
        conn.execute(sa.text(ins))
        # 实测：RAISE(ABORT) 经 pysqlite 映射为 IntegrityError（SQLITE_CONSTRAINT），
        # 并非 OperationalError；两类型均接受，match 保证触发器消息含"追加-only"
        with pytest.raises((sa.exc.IntegrityError, sa.exc.OperationalError), match="追加-only"):
            conn.execute(sa.text("UPDATE audit_events SET hash='x' WHERE event_id='e1'"))
        with pytest.raises((sa.exc.IntegrityError, sa.exc.OperationalError), match="追加-only"):
            conn.execute(sa.text("DELETE FROM audit_events WHERE event_id='e1'"))


def test_review_record_unique_binding(engine):
    upgrade_to_head(engine)
    ins = ("INSERT INTO review_records (review_id,object_id,version,content_hash,decision,reviewer,decided_at,note) "
           "VALUES (?,?,?,?,?,?,?,?)")
    with engine.begin() as conn:
        conn.exec_driver_sql(ins, ("rev_1", "obj_s1", 1, "h", "approved", "bob", "t", ""))
        with pytest.raises(sa.exc.IntegrityError):
            conn.exec_driver_sql(ins, ("rev_2", "obj_s1", 1, "h", "approved", "bob", "t2", ""))
        conn.exec_driver_sql(ins, ("rev_3", "obj_s1", 1, "h", "rejected", "bob", "t3", ""))  # 不同 decision 允许
