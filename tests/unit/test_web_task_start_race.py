"""TaskManager 启动竞态回归（OBS-M-020；R 会话专属测试）。

OBS-M-020 / P2：登记与 thread.start 之间可重复启动；finally 无条件 pop 可能
删除其他线程的登记。修复要求：登记与启动受同一并发保护；结束/启动失败只清理
本次所属登记；保留既有 run_token 持久化保护。
全部用 Fake/受控事件证明：不调用真实模型、不依赖 sleep 碰运气（等待一律为
有界的条件事件等待或条件轮询）。
"""
import sys
import threading
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from brflow.web import tasks as tasks_mod  # noqa: E402
from brflow.errors import BrflowError  # noqa: E402
from brflow.web.tasks import TaskAlreadyRunningError, TaskManager  # noqa: E402


class _FakeStore:
    engine = object()  # _work 会读取 store.engine 传给 run_task

    def get_task(self, task_id):
        return object()


class _FakeRegistry:
    def actor(self, user_id):
        return object()


class _FakeSettings:
    web_actor = "tester"


def _make_manager() -> TaskManager:
    return TaskManager(_FakeStore(), _FakeRegistry(), _FakeSettings())


def _wait_until(condition, timeout: float = 5.0) -> bool:
    """有界条件轮询（观察确定的退出条件，不靠固定 sleep 赌时序）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def _patch_adapters(monkeypatch) -> None:
    monkeypatch.setattr(tasks_mod, "task_execution_adapters", lambda store, task: None)


def _fake_run_task(calls: list, run_started: threading.Event,
                   finish_run: threading.Event):
    """第 1 次调用阻塞在 finish_run（可受控持有存活线程），后续调用立即返回。"""
    seq_lock = threading.Lock()
    seq = {"n": 0}

    def fake_run_task(store, engine, task_id, actor):
        with seq_lock:
            seq["n"] += 1
            n = seq["n"]
        calls.append(task_id)
        if n == 1:
            run_started.set()
            assert finish_run.wait(timeout=10), "finish_run 未到达（测试挂起保护）"

    return fake_run_task


def test_start_window_admits_only_one_registration(monkeypatch):
    """受控并发 start：登记+启动窗口内第二个请求不得登记第二个执行线程；
    释放后获得锁的一侧受控拒绝；run_task 仅执行一次。
    （旧实现锁外启动、窗口内 is_alive=False → 两次登记 → 红）"""
    manager = _make_manager()
    _patch_adapters(monkeypatch)
    calls: list = []
    run_started, finish_run = threading.Event(), threading.Event()
    monkeypatch.setattr(tasks_mod, "run_task",
                        _fake_run_task(calls, run_started, finish_run))

    entered = threading.Event()
    release = threading.Event()
    started_seq: list = []
    seq_lock = threading.Lock()

    class BlockingStartThread(threading.Thread):
        def start(self):  # 暂停在"已登记、尚未启动"窗口内
            with seq_lock:
                started_seq.append(self.name)
            entered.set()
            assert release.wait(timeout=10), "release 未到达（测试挂起保护）"
            super().start()

    monkeypatch.setattr(tasks_mod, "threading", types.SimpleNamespace(
        Thread=BlockingStartThread, current_thread=threading.current_thread))

    errors: dict = {}

    def h1():
        manager.start("t_race")

    t1 = threading.Thread(target=h1, daemon=True)
    t1.start()
    assert entered.wait(timeout=5), "第一次 start 未进入登记-启动窗口"

    def h2():
        try:
            manager.start("t_race")
            errors["h2"] = None
        except BaseException as exc:  # noqa: BLE001 - 测试收集任意异常
            errors["h2"] = exc

    t2 = threading.Thread(target=h2, daemon=True)
    t2.start()
    # 有界等待：旧实现此刻会登记并进入第二个线程的 start（started_seq 增长）；
    # 修复实现锁被 H1 持有到启动完成，两条件都不会发生（等待预期返回 False）
    _wait_until(lambda: len(started_seq) >= 2 or not t2.is_alive(), timeout=2.0)
    assert len(started_seq) == 1, (
        f"释放前出现第二次线程启动登记（OBS-M-020 旧缺陷复现）：{started_seq}")

    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive() and not t2.is_alive()
    assert isinstance(errors.get("h2"), TaskAlreadyRunningError), (
        f"第二个并发 start 应受控拒绝，实际：{errors.get('h2')!r}")
    assert run_started.wait(timeout=5)
    assert calls == ["t_race"], f"run_task 应仅执行一次，实际 {calls}"

    finish_run.set()
    assert _wait_until(lambda: not manager.running("t_race")), "工作线程退出后登记未清理"


def test_worker_exit_keeps_other_registration(monkeypatch):
    """一个工作线程退出不得清除另一个有效登记（旧实现 finally 无条件 pop → 红）。"""
    manager = _make_manager()
    _patch_adapters(monkeypatch)
    calls: list = []
    run_started, finish_run = threading.Event(), threading.Event()
    monkeypatch.setattr(tasks_mod, "run_task",
                        _fake_run_task(calls, run_started, finish_run))

    manager.start("t_keep")
    assert run_started.wait(timeout=5), "工作线程未进入执行"
    assert manager.running("t_keep")

    # 模拟"过期/被替换前登记"的工作线程退出：直接执行一次 _work（其 run_task
    # 立即返回并触发 finally 清理）；有效线程 T1 仍阻塞在执行中（存活可证）
    stale = threading.Thread(target=manager._work, args=("t_keep",), daemon=True)
    stale.start()
    stale.join(timeout=5)
    assert not stale.is_alive()

    assert manager.running("t_keep"), (
        "其他线程退出清除了仍有效的执行登记（OBS-M-020 旧缺陷复现）")

    finish_run.set()
    assert _wait_until(lambda: not manager.running("t_keep")), "有效线程完成后应清理登记"
    assert calls == ["t_keep", "t_keep"]


def test_failed_thread_start_cleans_up_and_allows_retry(monkeypatch):
    """线程启动失败：登记即清理（只清理本次所属），可受控重试成功。"""
    manager = _make_manager()
    _patch_adapters(monkeypatch)

    class ExplodingStartThread(threading.Thread):
        def start(self):
            raise RuntimeError("线程启动失败（测试注入）")

    monkeypatch.setattr(tasks_mod, "threading", types.SimpleNamespace(
        Thread=ExplodingStartThread, current_thread=threading.current_thread))
    with pytest.raises(RuntimeError):
        manager.start("t_retry")
    # 启动失败的登记不留死条目（旧实现遗留未启动线程的登记 → 红）
    with manager._lock:
        assert manager._threads.get("t_retry") is None

    # 恢复真实线程设施后可受控重试
    monkeypatch.setattr(tasks_mod, "threading", threading)
    run_started = threading.Event()

    def fake_run_task(store, engine, task_id, actor):
        run_started.set()

    monkeypatch.setattr(tasks_mod, "run_task", fake_run_task)
    manager.start("t_retry")
    assert run_started.wait(timeout=5), "重试应能正常启动执行"
    manager.shutdown(timeout=5)


def test_start_unknown_task_rejected(monkeypatch):
    """不存在的任务明确拒绝（既有行为保持）。"""

    class EmptyStore:
        def get_task(self, task_id):
            return None

    manager = TaskManager(EmptyStore(), _FakeRegistry(), _FakeSettings())
    with pytest.raises(BrflowError, match="任务不存在"):
        manager.start("nope")
