import pytest

from brflow.models.enums import TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.state_machine import (TRANSITIONS, StateTransitionError,
                                           acquire, assert_can_transition,
                                           transition)
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head


def test_transition_table_covers_spec():
    allowed = {("new", "processing"), ("processing", "pending_review"),
               ("processing", "failed"), ("failed", "processing"),
               ("processing", "processing"), ("pending_review", "approved"),
               ("approved", "pending_review"), ("exported", "pending_review"),
               ("pending_review", "failed"), ("approved", "exported"),
               ("exported", "exported")}
    assert allowed == set(TRANSITIONS.keys())
    assert ("publishing", "published") not in TRANSITIONS  # P2+ 预留不进转换表


def test_orphan_takeover_rejects_old_executor(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定：先建测试目录
    engine = make_engine(f"sqlite:///{settings.data_root / 'sm.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    store.create_task(BuildTask(task_id="task_9", status=TaskStatus.NEW, created_by="alice"))
    task, token1 = acquire(store, "task_9", {"new"}, None)
    assert task.status == TaskStatus.PROCESSING
    # 模拟硬终止：遗留 processing，另一执行者接管
    task2, token2 = acquire(store, "task_9", {"processing"}, token1)
    assert token2 != token1
    with pytest.raises(StateTransitionError, match="接管|执行者"):
        transition(store, engine, "task_9", token1, "processing", "pending_review", actor="alice")
    ok = transition(store, engine, "task_9", token2, "processing", "pending_review", actor="alice")
    assert ok.status == TaskStatus.PENDING_REVIEW


def test_invalid_transition_rejected(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定：先建测试目录
    engine = make_engine(f"sqlite:///{settings.data_root / 'sm2.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    store.create_task(BuildTask(task_id="task_10", status=TaskStatus.NEW, created_by="alice"))
    with pytest.raises(StateTransitionError):
        assert_can_transition("new", "exported")  # 不在转换表
