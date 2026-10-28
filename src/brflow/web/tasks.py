"""TaskManager：进程内任务执行线程登记（W4）。

纪律（计划 W4 / AGENTS §5）：
- 启动时**不自动接管**遗留 processing 任务：任务列表将其标注为"中断（服务上次
  运行未完成），可点击继续"；继续/重试都是用户显式动作；
- 同一任务进程内只允许一个执行线程（锁内登记）；跨进程/双执行的真正保护由
  run_token 条件写（acquire / commit_as_executor）负责——本登记只是快速失败的
  用户体验层，不是正确性依据；
- 执行即 run_task（acquire 接管语义）；阶段异常已在 run_task 内转换为 failed +
  审计 note，本模块不再改写任务状态，异常吞没仅保留进程不被拖垮。
"""
import threading

from ..errors import BrflowError
from ..pipeline.runner import run_task


class TaskAlreadyRunningError(BrflowError):
    """同一任务已有执行线程在运行（快速失败；双执行保护仍由 run_token 负责）。"""


class TaskManager:
    def __init__(self, store, registry, settings):
        self._store = store
        self._registry = registry
        self._settings = settings
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

    def running(self, task_id: str) -> bool:
        with self._lock:
            t = self._threads.get(task_id)
            return t is not None and t.is_alive()

    def start(self, task_id: str) -> None:
        """启动任务执行线程；已在运行则明确拒绝（不排队、不静默并发）。"""
        with self._lock:
            current = self._threads.get(task_id)
            if current is not None and current.is_alive():
                raise TaskAlreadyRunningError(
                    f"任务 {task_id} 正在运行中，请等待完成后再操作")
            thread = threading.Thread(target=self._work, args=(task_id,),
                                      name=f"brflow-task-{task_id}", daemon=True)
            self._threads[task_id] = thread
        thread.start()

    def _work(self, task_id: str) -> None:
        try:
            actor = self._registry.actor(self._settings.web_actor)
            run_task(self._store, self._store.engine, task_id, actor)
        except Exception:
            pass  # run_task 已把异常转为 failed + 审计 note（中文），此处无需重复处理
        finally:
            with self._lock:
                self._threads.pop(task_id, None)

    def shutdown(self, timeout: float = 5.0) -> None:
        """应用停止时尽力等待在跑任务（daemon 线程不阻塞退出；任务自身有检查点）。"""
        with self._lock:
            threads = [t for t in self._threads.values() if t.is_alive()]
        for t in threads:
            t.join(timeout=timeout)
