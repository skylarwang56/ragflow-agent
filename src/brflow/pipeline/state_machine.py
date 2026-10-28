"""任务状态机：显式转换表 + run_token 并发保护。

状态推进由程序负责（AGENTS.md §5）：所有合法转换先经 TRANSITIONS 白名单校验，
再以 commit_as_executor 条件写（WHERE id+run_token+status）落库——旧执行者在
被接管后提交必然 rowcount=0 被拒。成功后同批追加 task_transition 审计事件。

并发注意（T4 评审结论）：try_acquire_task 返回的 BuildTask 快照在极端竞态下
可能反映后继接管者；一律以返回元组中的 token 为权威，并发判断依赖
commit_as_executor 的条件写，不信任快照字段。
"""

from ..audit.service import append_event
from ..errors import StateTransitionError
from ..models.tasks import BuildTask
from ..storage.repo import Store
from ..storage.tables import build_tasks
from ..util import utc_now_iso

# 键=(from, to)，值=触发说明。publishing/published 为 P2+ 预留，不进转换表。
TRANSITIONS: dict[tuple[str, str], str] = {
    ("new", "processing"): "task run",
    ("processing", "pending_review"): "草稿+检查完成",
    ("processing", "failed"): "异常/中断",
    ("failed", "processing"): "task resume",
    ("processing", "processing"): "task resume 接管遗留任务",
    ("pending_review", "approved"): "范围内全部有效批准且阻断 Finding 已消解",
    ("approved", "pending_review"): "批准后修订",
    ("exported", "pending_review"): "导出后修订/新批次范围变化",
    ("pending_review", "failed"): "异常",
    ("approved", "exported"): "export package 成功",
    ("exported", "exported"): "显式新批次（同一有效批准范围）",
}


def assert_can_transition(from_status: str, to_status: str) -> None:
    """(from, to) 不在转换表内 → StateTransitionError。"""
    if (from_status, to_status) not in TRANSITIONS:
        raise StateTransitionError(f"状态转换不允许：{from_status} → {to_status}")


def acquire(store: Store, task_id: str, from_statuses: set[str],
            expect_token: str | None) -> tuple[BuildTask, str]:
    """封装 try_acquire_task；未命中（状态漂移/已被接管）→ StateTransitionError。

    返回元组中的 token 是唯一权威凭据；快照字段不做并发判断依据。
    """
    got = store.try_acquire_task(task_id, from_statuses, expect_token)
    if got is None:
        raise StateTransitionError("任务状态不允许该操作，或已被其他执行者接管")
    return got


def transition(store: Store, engine, task_id: str, token: str,
               from_status: str, to_status: str, actor: str, note: str = "") -> BuildTask:
    """校验转换 → 单事务内完成 run_token 条件写推进状态 + 追加审计事件。

    P1 PR-8（交付说明 §1.6(b) 收敛，评估记录 docs/1.1.0.0/评估-transition与
    审计同事务化.md）：状态提交与审计事件**同事务**——审计写入失败则状态推进
    一并回滚，消除"状态已变更而审计缺失"窗口与"状态已提交却报错"的语义倒置。
    实现为在自己的事务上委托 transition_in_conn（与修订/导出的同事务纪律同一代码路径）。
    条件写未命中（含旧执行者）抛 StateTransitionError，事务回滚不产生任何写入。

    commit_as_executor 保留给 runner 的检查点/指纹 patch（无状态语义的单字段条件写）。
    返回提交后的最新任务快照。
    """
    assert_can_transition(from_status, to_status)
    with engine.begin() as conn:
        transition_in_conn(conn, task_id, token, from_status, to_status, actor, note)
    return store.get_task(task_id)


def transition_in_conn(conn, task_id: str, token: str, from_status: str,
                       to_status: str, actor: str, note: str = "") -> None:
    """在**调用方事务的 conn** 上校验白名单并条件推进状态 + 追加事件。

    与 transition 的差异：不另开事务——状态推进、审计事件与调用方业务写入
    （对象包导出场景为快照 ready）同事务提交，满足"业务变更 + 状态推进 +
    审计事件 = 同一事务"纪律。条件写未命中 → StateTransitionError，
    调用方事务整体回滚（快照保持 preparing，可恢复）。
    """
    assert_can_transition(from_status, to_status)
    stmt = build_tasks.update().where(
        build_tasks.c.id == task_id,
        build_tasks.c.run_token == token,
        build_tasks.c.status == from_status,
    ).values(status=to_status, updated_at=utc_now_iso())
    if conn.execute(stmt).rowcount != 1:
        raise StateTransitionError(
            f"提交被拒：任务 {task_id} 不再处于 {from_status}，或执行者已失效（被新执行者接管）")
    append_event(conn, actor=actor, action="task_transition",
                 entity_type="task", entity_id=task_id, task_id=task_id,
                 details={"from": from_status, "to": to_status, "note": note,
                          "at": utc_now_iso()})
