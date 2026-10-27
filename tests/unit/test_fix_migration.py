"""F3 修复永久测试（外部复核 P2：R4 保护仅对新建库生效）：

迁移 0002 为旧 0001 库补齐 audit_events.prev_hash 唯一约束——旧库（已应用
0001 不会重跑）升级后与新建库逐字段一致（内联约束，get_unique_constraints
可判），并发追加受 R4 同事务重试保护；历史数据已断链（prev 重复）→ 升级
显式拒绝、原数据未动（alembic 事务回滚，版本停在 0001）。

旧库构造沿用复核补测方式：`git show 4074524:src/brflow/storage/tables.py` 的
真实基线表定义（不猜测旧 schema）+ alembic_version='0001' + 追加-only 触发器；
不借用、不修改任何用户运行库。
"""
import subprocess
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import event, inspect, text

from brflow.audit.service import AuditVerifier, append_event
from brflow.auth.service import load_identities
from brflow.models.enums import TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.review.service import approve
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import (current_revision, head_revision,
                                   upgrade_to_head)
from brflow.storage.tables import audit_events

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "examples/demo/parse_result_manual.json"
BASELINE_COMMIT = "4074524"  # 修复批次前的基线提交（旧 0001 表定义来源，永久在历史中）


def _create_baseline_database(engine) -> None:
    """按真实基线提交的表定义构造旧 0001 库（含 alembic 版本标记与追加-only 触发器）。"""
    source = subprocess.run(
        ["git", "show", f"{BASELINE_COMMIT}:src/brflow/storage/tables.py"], cwd=ROOT,
        capture_output=True, encoding="utf-8", check=True).stdout
    module = types.ModuleType("brflow_fix_migration_baseline_tables")
    exec(compile(source, f"{BASELINE_COMMIT}:src/brflow/storage/tables.py", "exec"),
         module.__dict__)
    module.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE alembic_version "
            "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        conn.exec_driver_sql(
            "INSERT INTO alembic_version (version_num) VALUES ('0001')")
        conn.exec_driver_sql(
            "CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'append-only'); END")
        conn.exec_driver_sql(
            "CREATE TRIGGER audit_events_no_delete BEFORE DELETE ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'append-only'); END")


def _prev_hash_protected(engine) -> bool:
    """prev_hash 唯一保护是否生效（内联约束或命名唯一索引任一）。"""
    insp = inspect(engine)
    for c in insp.get_unique_constraints("audit_events"):
        if list(c["column_names"]) == ["prev_hash"]:
            return True
    for ix in insp.get_indexes("audit_events"):
        if ix.get("unique") and list(ix["column_names"]) == ["prev_hash"]:
            return True
    return False


def test_upgrade_0001_legacy_db_gains_prev_hash_unique_index(tmp_path):
    """旧 0001 库 upgrade_to_head → 0002、prev_hash 唯一约束存在（内联约束，
    与新建库反射一致）、审计链正常工作。"""
    engine = make_engine(f"sqlite:///{tmp_path / 'legacy.sqlite3'}")
    try:
        _create_baseline_database(engine)
        assert current_revision(engine) == "0001"
        assert not _prev_hash_protected(engine)  # 前提：旧库确实无保护
        upgrade_to_head(engine)
        assert current_revision(engine) == head_revision() == "0002"
        assert _prev_hash_protected(engine)
        # 升级后审计链正常工作
        with engine.begin() as conn:
            append_event(conn, actor="alice", action="post_upgrade",
                         entity_type="test", entity_id="e1")
        assert AuditVerifier.verify(engine) == []
    finally:
        engine.dispose()


def test_upgraded_legacy_db_survives_concurrent_approvals(env, tmp_path):
    """复核补测等价：升级后的旧 0001 库跑真实 runner + 双连接并发 approve →
    两次批准成功、恰一次冲突重试、verify 零断链（R4 在旧库上真实生效）。"""
    store, engine, settings, registry = env
    _create_baseline_database(engine)
    upgrade_to_head(engine)
    old_store = Store(engine, settings)
    doc_id = register_document(old_store, settings, DEMO)
    old_store.create_task(BuildTask(task_id="task_f3_race", status=TaskStatus.NEW,
                                    created_by="alice", document_ids=[doc_id]))
    run_task(old_store, engine, "task_f3_race", registry.actor("alice"))
    task = old_store.get_task("task_f3_race")
    targets = [old_store.get_object(o, v)
               for o, v in list(task.scope["object_versions"].items())[:2]]
    barrier = threading.Barrier(2)
    attempts = {"n": 0}

    def synchronize_initial_inserts(conn, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO audit_events"):
            attempts["n"] += 1
            if attempts["n"] <= 2:  # 仅双方首试配对；重试条不等待
                barrier.wait(timeout=10)

    event.listen(engine, "before_cursor_execute", synchronize_initial_inserts)
    try:
        def approve_one(obj):
            return approve(old_store, engine, registry.actor("bob"),
                           obj.object_id, obj.version)

        with ThreadPoolExecutor(max_workers=2) as pool:
            records = list(pool.map(approve_one, targets))
    finally:
        event.remove(engine, "before_cursor_execute", synchronize_initial_inserts)
    assert len(records) == 2 and len({r.review_id for r in records}) == 2
    assert attempts["n"] == 3, f"attempts={attempts['n']}（期望 2 成功 + 1 冲突重试）"
    assert AuditVerifier.verify(engine) == []


def test_upgrade_rejects_broken_history_and_preserves_data(tmp_path):
    """历史数据 prev 重复（链已损坏）→ 升级显式拒绝（中文明确错误）；
    alembic 事务回滚：版本停在 0001、事件行数与追加-only 触发器原样保留。"""
    engine = make_engine(f"sqlite:///{tmp_path / 'broken.sqlite3'}")
    try:
        _create_baseline_database(engine)
        with engine.begin() as conn:
            for i in range(2):  # 旧库无唯一约束：同 prev 双行可写入（即损坏形态）
                conn.execute(audit_events.insert().values(
                    event_id=f"evt_dup_{i}", ts="2026-01-01T00:00:00Z",
                    actor="legacy", action="legacy", entity_type="test",
                    entity_id=f"d{i}", details={}, prev_hash="GENESIS",
                    hash=f"h_dup_{i}"))
        with pytest.raises(RuntimeError, match="重复 prev_hash"):
            upgrade_to_head(engine)
        assert current_revision(engine) == "0001"
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM audit_events")).scalar() == 2
        # 触发器仍在：UPDATE 被拒（原数据未被升级过程改动）
        with pytest.raises(Exception, match="append-only"):
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    "UPDATE audit_events SET actor='tampered' "
                    "WHERE event_id='evt_dup_0'")
    finally:
        engine.dispose()


def test_upgrade_clears_residual_staging_table(tmp_path):
    """复审订正（原子性实测）：staging 建表为 pysqlite 下 DDL autocommit、不随
    事务回滚——上次失败尝试可能残留空 audit_events_new。建表前 DROP IF EXISTS
    自愈：升级成功、残留被清理、终态与全新升级一致。"""
    engine = make_engine(f"sqlite:///{tmp_path / 'residual.sqlite3'}")
    try:
        _create_baseline_database(engine)
        with engine.begin() as conn:  # 预置失败尝试可能残留的空 staging 表
            conn.exec_driver_sql(
                "CREATE TABLE audit_events_new (event_id VARCHAR PRIMARY KEY)")
        upgrade_to_head(engine)
        assert current_revision(engine) == head_revision() == "0002"
        names = set(inspect(engine).get_table_names())
        assert "audit_events" in names and "audit_events_new" not in names
        assert _prev_hash_protected(engine)
        with engine.connect() as conn:
            assert conn.execute(
                text("SELECT COUNT(*) FROM audit_events")).scalar() == 0
    finally:
        engine.dispose()


@pytest.fixture()
def env(settings, tmp_path):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    settings.identities_file.write_text(
        (ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"),
        encoding="utf-8")
    registry = load_identities(settings.identities_file)
    engine = make_engine(f"sqlite:///{tmp_path / 'legacy_race.sqlite3'}")
    try:
        yield Store(engine, settings), engine, settings, registry
    finally:
        engine.dispose()
