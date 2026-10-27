import pytest
import sqlalchemy as sa

from brflow.audit.service import AuditVerifier, append_event
from brflow.errors import BrflowError
from brflow.hashing import canonical_hash
from brflow.storage.db import make_engine
from brflow.storage.schema import upgrade_to_head
from brflow.storage.tables import audit_events


@pytest.fixture()
def engine(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 测试自备目录；make_engine 不得静默建库
    e = make_engine(f"sqlite:///{settings.data_root / 'a.sqlite3'}")
    upgrade_to_head(e)
    return e


def test_chain_grows_and_verifies(engine):
    for i in range(3):
        with engine.begin() as conn:
            append_event(conn, actor="alice", action="task_create",
                         entity_type="task", entity_id=f"task_{i}")
    problems = AuditVerifier.verify(engine)
    assert problems == []


def test_tamper_detected(engine):
    with engine.begin() as conn:
        append_event(conn, actor="alice", action="task_create", entity_type="task", entity_id="t1")
    # 计划假设 UPDATE 会抛 BrflowError；实测（与 T3 一致）：RAISE(ABORT) 经 pysqlite
    # 映射为 IntegrityError（SQLITE_CONSTRAINT），它不是 BrflowError 子类。
    # 元组断言保留计划意图（若未来封装为业务错误仍通过）并容纳实测类型。
    with pytest.raises((sa.exc.IntegrityError, BrflowError), match="追加-only"):
        with engine.begin() as conn:  # 触发器拒绝 → 追加-only 生效
            conn.execute(sa.text("UPDATE audit_events SET details=:d WHERE seq=1"), {"d": '{"x":1}'})


def test_verify_detects_broken_link_from_manual_insert(engine):
    # 追加-only 触发器下无法 UPDATE/DELETE，但"追加"(INSERT) 本身合法——
    # 哈希链的价值必须覆盖伪造追加行：本行 prev_hash 指向从未存在的假头
    # （R4 起 prev_hash 唯一约束会直接拦截"重复同一真实 prev"的伪造，
    # 故用不冲突的假值保持本用例的检测语义），且自身 hash 计算正确（更隐蔽
    # 的攻击），verify 必须报告该 seq 断链。
    with engine.begin() as conn:
        append_event(conn, actor="alice", action="task_create", entity_type="task", entity_id="t1")
    forged = {
        "event_id": "evt_forged", "ts": "2026-01-01T00:00:00Z", "actor": "mallory",
        "action": "forge", "entity_type": "task", "entity_id": "t1",
        "entity_version": None, "content_hash": None, "task_id": None,
        "details": {}, "prev_hash": "FORGED_FAKE_HEAD",
    }
    with engine.begin() as conn:
        conn.execute(audit_events.insert().values(**forged, hash=canonical_hash(forged)))
    with engine.connect() as conn:
        seq = conn.execute(
            sa.text("SELECT seq FROM audit_events WHERE event_id='evt_forged'")).scalar()
    problems = AuditVerifier.verify(engine)
    assert len(problems) == 1, problems  # 唯一问题指向伪造行；真实事件不得误报
    assert f"seq={seq}" in problems[0] and "断链" in problems[0]
