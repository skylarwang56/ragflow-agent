"""诊断模块单测（计划 Task 18）：

- ``migrate_check`` 三态：一致 / 未初始化（复用 T17 守卫语义提示 init）/
  落后（指名 current+head）；
- ``check_sqlite_integrity`` 两分支：ok 与"返回非 ok"（评审指出的缺口）；
- ``audit_chain_check``：计数与断链指名 seq；
- ``doctor_report`` 聚合：全通过 / 库缺失 / 库损坏 / 审计断链 / 身份配置异常。

check_sqlite_integrity 非 ok 分支的可达性实测（Windows / py3.14 / pysqlite，
probe 记录于本任务提交说明）：数据页字节翻转（含页类型字节、整页清零）与
writable_schema 改 rootpage 的逻辑损坏，quick_check 在**执行时**即抛
DatabaseError（"database disk image is malformed"），走异常翻译分支（unit
test_db 已覆盖）；"返回错误行但语句不抛"的损坏无法用字节翻转稳定构造。
故按任务简报允许的方案，以 monkeypatch pragma 返回值钉住该分支契约。
"""
import sqlite3
from pathlib import Path

import pytest
import sqlalchemy as sa

from brflow.audit.service import append_event
from brflow.diagnostics import audit_chain_check, doctor_report
from brflow.diagnostics.migrate_check import migrate_check
from brflow.errors import StorageCorruptError
from brflow.hashing import canonical_hash
from brflow.storage.db import check_sqlite_integrity, make_engine
from brflow.storage.schema import head_revision, upgrade_to_head
from brflow.storage.tables import audit_events

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / "config" / "identities.example.json"

_ITEMS = ("完整性", "迁移版本", "审计链", "身份配置")


@pytest.fixture()
def engine(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定：测试建库先 mkdir data_root
    e = make_engine(f"sqlite:///{settings.data_root / 'diag.sqlite3'}")
    upgrade_to_head(e)
    return e


def _seed_identities(settings) -> Path:
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    settings.identities_file.write_bytes(SEED.read_bytes())
    return settings.identities_file


def _db_path(settings) -> Path:
    return Path(settings.db_url.removeprefix("sqlite:///"))


def _items_by_name(report: dict) -> dict:
    return {i["item"]: i for i in report}


# ---- migrate_check：三态 ----

def test_migrate_check_consistent(engine):
    r = migrate_check(engine)
    assert r["ok"] is True
    assert r["current"] == r["head"] == head_revision()
    assert r["mismatch_reason"] is None


def test_migrate_check_uninitialized_hints_init(settings):
    """有效 sqlite 但从未迁移（外部工具/静默空库，T17 场景）→ ok=False + init 提示。"""
    settings.data_root.mkdir(parents=True, exist_ok=True)
    p = settings.data_root / "foreign.sqlite3"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE foreign_tool (x INTEGER)")
    con.commit()
    con.close()
    engine = make_engine(f"sqlite:///{p.as_posix()}")
    r = migrate_check(engine)
    assert r["ok"] is False and r["current"] is None
    assert "未初始化" in r["mismatch_reason"] and "brflow init" in r["mismatch_reason"]


def test_migrate_check_behind_names_current_and_head(engine, monkeypatch):
    # 注意：diagnostics 包把同名函数 re-export 为包属性，``import ... as`` 会绑到
    # 函数；按模块全名从 sys.modules 取子模块再打补丁。
    import sys

    from brflow.storage.schema import current_revision

    mc = sys.modules["brflow.diagnostics.migrate_check"]
    monkeypatch.setattr(mc, "head_revision", lambda: "9999")
    r = migrate_check(engine)
    assert r["ok"] is False
    # current 动态取库内实际版本（F3：迁移链增长到 0002 后仍成立）
    assert r["current"] == current_revision(engine) and r["head"] == "9999"
    assert current_revision(engine) in r["mismatch_reason"] and "9999" in r["mismatch_reason"]
    assert "db upgrade" in r["mismatch_reason"]


# ---- check_sqlite_integrity：两分支 ----

def test_integrity_ok_on_healthy_db(engine):
    check_sqlite_integrity(engine)  # 不抛 = 通过


def test_integrity_non_ok_branch_raises_storage_corrupt(settings, monkeypatch):
    """评审缺口：``result != "ok"`` 分支——非 ok 必须 StorageCorruptError，
    消息带 quick_check 实际输出与 --isolate-corrupted 指引，不得静默继续。"""
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{settings.data_root / 'healthy.sqlite3'}")
    upgrade_to_head(engine)
    from sqlalchemy.engine import Connection

    class _FakeResult:
        def scalar(self):
            return "*** in database main - page 4 is never used"

    def _fake_exec_driver_sql(self, statement, *args, **kwargs):
        assert "quick_check" in statement  # 仅拦完整性 pragma
        return _FakeResult()

    monkeypatch.setattr(Connection, "exec_driver_sql", _fake_exec_driver_sql)
    with pytest.raises(StorageCorruptError) as ei:
        check_sqlite_integrity(engine)
    assert "page 4 is never used" in str(ei.value)
    assert "--isolate-corrupted" in str(ei.value)


# ---- audit_chain_check：计数与断链指名 seq ----

def test_audit_chain_check_ok_counts_events(engine):
    with engine.begin() as conn:
        append_event(conn, actor="alice", action="task_create",
                     entity_type="task", entity_id="t1")
        append_event(conn, actor="alice", action="task_create",
                     entity_type="task", entity_id="t2")
    ok, detail = audit_chain_check(engine)
    assert ok is True
    assert detail == "完整 2 条事件"


def test_audit_chain_check_names_forged_seq(engine):
    """追加-only 触发器只拒 UPDATE/DELETE；伪造合法 INSERT（自身 hash 正确、
    prev_hash 指向从未存在的假头）是真实威胁面，必须检出并指名 seq。
    （R4 起 prev_hash 唯一约束会写入时直接拦截"重复同一真实 prev"的伪造，
    故本用例用不冲突的假 prev 保持链校验的检测语义。）"""
    with engine.begin() as conn:
        append_event(conn, actor="alice", action="task_create",
                     entity_type="task", entity_id="t1")
    forged = {"event_id": "evt_forged", "ts": "2026-01-01T00:00:00Z", "actor": "mallory",
              "action": "forge", "entity_type": "task", "entity_id": "t1",
              "entity_version": None, "content_hash": None, "task_id": None,
              "details": {}, "prev_hash": "FORGED_FAKE_HEAD"}
    with engine.begin() as conn:
        conn.execute(audit_events.insert().values(**forged, hash=canonical_hash(forged)))
    with engine.connect() as conn:
        seq = conn.execute(
            sa.text("SELECT seq FROM audit_events WHERE event_id='evt_forged'")).scalar()
    ok, detail = audit_chain_check(engine)
    assert ok is False
    assert f"seq={seq}" in detail and "断链" in detail


# ---- doctor_report：聚合 ----

def test_doctor_all_ok(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    engine.dispose()
    _seed_identities(settings)
    report = doctor_report(settings)
    items = _items_by_name(report)
    assert set(items) == set(_ITEMS)
    assert all(i["ok"] for i in report), report
    assert "条事件" in items["审计链"]["detail"]
    assert "不代表 MySQL 兼容" in items["迁移版本"]["detail"]


def test_doctor_missing_db_hints_init(settings):
    """目录在、库文件缺（T17 教训子情形）：库相关三项失败且提示 init，总体失败。"""
    settings.data_root.mkdir(parents=True, exist_ok=True)
    _seed_identities(settings)
    report = doctor_report(settings)
    items = _items_by_name(report)
    assert items["完整性"]["ok"] is False
    assert "brflow init" in items["完整性"]["detail"]
    assert items["迁移版本"]["ok"] is False
    assert items["审计链"]["ok"] is False
    assert items["身份配置"]["ok"] is True
    assert not all(i["ok"] for i in report)


def test_doctor_reports_corrupt_db(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    engine.dispose()
    _seed_identities(settings)
    db = _db_path(settings)
    raw = bytearray(db.read_bytes())
    raw[100:108] = b"DEADBEEF"  # 破坏页 1（同 unit/test_db 与 e2e 守卫实测位）
    db.write_bytes(bytes(raw))
    report = doctor_report(settings)
    items = _items_by_name(report)
    assert items["完整性"]["ok"] is False
    assert "隔离" in items["完整性"]["detail"] or "损坏" in items["完整性"]["detail"]
    assert items["迁移版本"]["ok"] is False  # 未检查（库不可用）也计失败
    assert items["审计链"]["ok"] is False


def test_doctor_detects_broken_audit_chain(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    with engine.begin() as conn:
        append_event(conn, actor="alice", action="task_create",
                     entity_type="task", entity_id="t1")
    forged = {"event_id": "evt_forged_doc", "ts": "2026-01-01T00:00:00Z",
              "actor": "mallory", "action": "forge", "entity_type": "task",
              "entity_id": "t1", "entity_version": None, "content_hash": None,
              "task_id": None, "details": {}, "prev_hash": "FORGED_FAKE_HEAD"}
    # R4 起 prev_hash 唯一约束拦截"重复真实 prev"的伪造，假头保持检测语义
    with engine.begin() as conn:
        conn.execute(audit_events.insert().values(**forged, hash=canonical_hash(forged)))
    engine.dispose()
    _seed_identities(settings)
    report = doctor_report(settings)
    items = _items_by_name(report)
    assert items["完整性"]["ok"] is True and items["迁移版本"]["ok"] is True
    assert items["审计链"]["ok"] is False
    assert "seq=" in items["审计链"]["detail"]
    assert not all(i["ok"] for i in report)


def test_doctor_reports_missing_identities(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    engine.dispose()
    # 身份配置缺省（未 init --identities）：独立于库，始终检查
    report = doctor_report(settings)
    items = _items_by_name(report)
    assert items["身份配置"]["ok"] is False
    assert "身份配置" in items["身份配置"]["detail"] or "identities" in items["身份配置"]["detail"]


def test_doctor_reports_broken_identities(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    engine.dispose()
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    settings.identities_file.write_text('{"users": [{"user_id": "x", "roles": ["root"]}]}',
                                        encoding="utf-8")
    report = doctor_report(settings)
    items = _items_by_name(report)
    assert items["身份配置"]["ok"] is False
    assert "roles" in items["身份配置"]["detail"]


# ---- PR-5：head_revision 读取失败 → 诊断项失败态（交付说明 §1.7 设防） ----

def test_migrate_check_head_read_failure(engine, monkeypatch):
    """head_revision 抛异常（迁移脚本目录缺失/损坏等）→ 失败态字典而非裸异常。"""
    import sys

    mc = sys.modules["brflow.diagnostics.migrate_check"]

    def _boom():
        raise FileNotFoundError("migrations 目录缺失")

    monkeypatch.setattr(mc, "head_revision", _boom)
    r = migrate_check(engine)
    assert r["ok"] is False and r["head"] is None and r["current"] is None
    assert "head 读取失败" in r["mismatch_reason"]
    assert "migrations 目录缺失" in r["mismatch_reason"]


def test_doctor_head_read_failure_is_item_not_crash(settings, monkeypatch):
    """doctor 对坏环境自身绝不抛（诊断模块边界）：head 读取失败降级为迁移版本
    项失败（总体退出码依既有规则非 0），审计链按"未检查"计，不产生裸 traceback。"""
    import sys

    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    engine.dispose()
    _seed_identities(settings)
    mc = sys.modules["brflow.diagnostics.migrate_check"]

    def _boom():
        raise RuntimeError("脚本目录损坏")

    monkeypatch.setattr(mc, "head_revision", _boom)
    report = doctor_report(settings)  # 不抛 = 无裸 traceback 的服务层前提
    items = _items_by_name(report)
    assert items["迁移版本"]["ok"] is False
    assert "head 读取失败" in items["迁移版本"]["detail"]
    assert "脚本目录损坏" in items["迁移版本"]["detail"]
    assert items["审计链"]["ok"] is False
    assert "未检查" in items["审计链"]["detail"]
    assert not all(i["ok"] for i in report)


# ---- PR-6：--full 全量逻辑复核（交付说明 §1.1 收敛项） ----

def _seed_full_check_world(settings, engine):
    """runner 口径直插：1 资产 + 1 步骤（配图计入哈希）+ 1 流程（关系快照计入哈希）。"""
    from brflow.hashing import canonical_hash, object_content_payload
    from brflow.models.assets import Asset
    from brflow.models.enums import AssetOrigin, ObjectType, ReviewState
    from brflow.models.objects import ObjectVersion
    from brflow.models.relations import FlowStepRef
    from brflow.storage import ids
    from brflow.storage.repo import Store

    store = Store(engine, settings)
    sha = "a" * 64
    store.insert_asset(Asset(asset_id="ast_fullcheck", rel_path="fullcheck.svg",
                             sha256=sha, byte_size=10, origin=AssetOrigin.SIMULATED,
                             access_labels=["general"]))
    s1 = ObjectVersion(object_id=ids.new_object_id(), version=1, otype=ObjectType.STEP,
                       title="复核步骤（虚构）", body="复核正文（虚构）",
                       image_refs=["ast_fullcheck"], applicability={}, source_refs=[],
                       access_labels=["general"], review_state=ReviewState.APPROVED)
    store.insert_object(s1, canonical_hash(object_content_payload(s1, {"ast_fullcheck": sha})))
    fid = ids.new_object_id()
    rels = [FlowStepRef(flow_object_id=fid, flow_version=1, step_object_id=s1.object_id,
                        step_version=1, position=1, conditions={})]
    flow = ObjectVersion(object_id=fid, version=1, otype=ObjectType.PROCESS,
                         title="复核流程（虚构）", body="流程正文（虚构）", image_refs=[],
                         applicability={}, source_refs=[], access_labels=["general"],
                         review_state=ReviewState.APPROVED)
    store.insert_object(flow, canonical_hash(object_content_payload(
        flow, {}, relation_snapshot=[r.model_dump() for r in rels])))
    store.replace_flow_relations(fid, 1, rels)
    return s1, flow


def test_full_object_hash_check_consistent_reports_count(settings, engine):
    from brflow.diagnostics.migrate_check import full_object_hash_check

    _seed_full_check_world(settings, engine)
    r = full_object_hash_check(engine)
    assert r["ok"] is True and r["checked"] == 2 and r["mismatches"] == []


def test_full_object_hash_check_names_tampered_object(settings, engine):
    """篡改一对象正文字节（存储值与重算哈希脱钩）→ 指名该对象版本，只读不修复。"""
    import sqlalchemy as sa
    from brflow.diagnostics.migrate_check import full_object_hash_check

    s1, _flow = _seed_full_check_world(settings, engine)
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE object_versions SET body=:b WHERE object_id=:o"),
                     {"b": "被篡改正文（演示）", "o": s1.object_id})
    r = full_object_hash_check(engine)
    assert r["ok"] is False and r["checked"] == 2
    assert {"object_id": s1.object_id, "version": 1} in r["mismatches"]
